from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import random
import shutil
import sys
import threading
import time
import warnings
import webbrowser
from collections.abc import Callable, Iterator
from datetime import date, datetime
from enum import Enum
from functools import cached_property, wraps
from http.server import BaseHTTPRequestHandler, HTTPServer
from inspect import getmembers, isfunction
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

import httpx2
from platformdirs import user_cache_dir, user_data_dir
from pydantic import SecretStr

from . import _frames, _renames, _transport
from ._frames import FrameOutput, set_output
from .constants import DEFAULT_SCOPE, DEFAULT_URL, USER_AGENT
from .exceptions import (
    SweatStackAPIError,
    SweatStackAuthError,
    SweatStackBadRequestError,
    SweatStackConnectionError,
    SweatStackNotFoundError,
    SweatStackRateLimitError,
    SweatStackServerError,
    SweatStackTokenRefreshError,
)
from .resources import (
    Activities,
    Dailies,
    OAuth,
    Portal,
    Profile,
    Sources,
    Teams,
    Tests,
    Traces,
    Users,
)
from .schemas import (
    AccountStatusResponse,
    ActivityDetails,
    ActivitySummary,
    ApplicationMemberRole,
    AuthorizedTeamResponse,
    BackfillStatus,
    Capability,
    CapabilityStatus,
    DailyMeasure,
    DailyResponse,
    IssueStatus,
    Marker,
    Metric,
    Modifier,
    PortalDestination,
    PortalSessionResponse,
    Scope,
    SourceError,
    SourceResponse,
    SourceStatus,
    Sport,
    StatusIssueCode,
    StatusIssueResponse,
    TeamResponse,
    TestDetails,
    TestResults,
    TestSummary,
    TokenResponse,
    TraceDetails,
    TraceResolution,
    UserInfoResponse,
    UserResponse,
    UserSummary,
    WriterKind,
)
from .utils import decode_jwt_body, make_dataframe_streamlit_compatible

logger = logging.getLogger(__name__)

# Refresh tokens this many seconds before they expire to avoid race conditions
TOKEN_EXPIRY_MARGIN_SECONDS = 5

# The line to show next to a parquet response's data; absent when nothing came from a platform.
ATTRIBUTION_HEADER = "SweatStack-Attribution"

# Module-level cache configuration. None = caching disabled.
_cache_config: dict | None = None


def enable_cache(path: str | None = None) -> None:
    """Enable local caching of longitudinal responses.

    Args:
        path: Optional custom cache directory. Defaults to the platform cache dir.
    """
    global _cache_config
    _cache_config = {"path": path}


AUTH_SUCCESSFUL_RESPONSE = """<!DOCTYPE html>
<html>
<head>
    <style>
        body { max-width: 600px; margin: 40px auto; text-align: center; }
        h1 { color: #2C3E50; font-size: 24px; }
        p { color: #34495E; font-size: 18px; }
    </style>
</head>
<body>
    <img src="https://sweatstack.no/images/sweat-stack-python-client.png" alt="SweatStack Logo" style="width: 200px; margin: 20px auto; display: block;">
    <h1>Successfully authenticated with SweatStack!</h1>
    <p>You have successfully authenticated using the SweatStack Python client library. You can now close this window and return to your Python environment.</p>
</body>
</html>"""
OAUTH2_CLIENT_ID = "5382f68b0d254378"


def _to_secret(value: str | SecretStr | None) -> SecretStr | None:
    """Convert a string to SecretStr, or return None if value is None."""
    if value is None:
        return None
    if isinstance(value, SecretStr):
        return value
    return SecretStr(value)


_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
# Frames the SDK passes through on its way to the caller: its own, and ``contextlib``'s, since
# a request renews the token on entering ``with self._http_client()``.
_INTERNAL_FILES = (_PACKAGE_DIR, contextlib.__file__)


def _warn_at_caller(message: str, category: type[Warning]) -> None:
    """Warn at the first frame outside the SDK, so the warning names the caller's line.

    A fixed ``stacklevel`` cannot: the same warning is reached through many internal paths.
    (``skip_file_prefixes`` does this from Python 3.12; the SDK supports 3.11.)
    """
    frame, stacklevel = sys._getframe(0), 1
    while frame is not None and frame.f_code.co_filename.startswith(_INTERNAL_FILES):
        frame, stacklevel = frame.f_back, stacklevel + 1
    warnings.warn(message, category, stacklevel=stacklevel)


def _is_expired(access_token: str) -> bool:
    """Whether a JWT access token expires within the safety margin.

    Raises:
        SweatStackTokenRefreshError: If the token is not a JWT or has no ``exp`` claim.
    """
    try:
        payload = decode_jwt_body(access_token)
    except Exception as e:
        raise SweatStackTokenRefreshError(f"Invalid access token: {e}") from e
    expires_at = payload.get("exp")
    if expires_at is None:
        raise SweatStackTokenRefreshError("Access token missing 'exp' claim")
    return expires_at - TOKEN_EXPIRY_MARGIN_SECONDS < time.time()


class Client:
    """The SweatStack API client.

    Every endpoint group is an attribute named after its URL segment: ``client.activities``,
    ``client.traces``, ``client.tests``, ``client.dailies``, ``client.profile``,
    ``client.users``, ``client.teams``, ``client.portal`` and ``client.oauth``.

    Create one client per user. In a script or notebook, ``Client()`` finds your credentials
    (``authenticate()``, the ``SWEATSTACK_API_KEY`` environment variable, or the tokens saved
    by an earlier sign-in). In an app, use the client the FastAPI or Streamlit helper hands
    you for each signed-in user, or build one from that user's tokens with
    ``ambient_credentials=False``.

    Examples:
        ```python
        from sweatstack import Client

        client = Client()
        client.authenticate()  # opens the browser only when no saved sign-in exists
        latest = client.activities.latest()
        data = client.activities.data(latest.id)
        ```
    """

    # Class-level defaults, so an instance built without ``__init__`` (as the tests do) still
    # resolves them. See ``__init__`` for what each one means.
    output: FrameOutput | None = None
    timeout: float = 60.0
    max_retries: int = 2
    ambient_credentials: bool = True
    _api_key: SecretStr | None = None
    _refresh_token: SecretStr | None = None
    # The app credentials given to the client; see ``_app`` for the ones a refresh uses.
    _client_id: str | None = None
    _client_secret: SecretStr | None = None
    # The app that issued a refresh token loaded from the environment, as SWEATSTACK_CLIENT_ID
    # and SWEATSTACK_CLIENT_SECRET name it. Cleared when a refresh token is set from elsewhere.
    _environment_app: tuple[str, SecretStr | None] | None = None
    # Whether this client's tokens live in the token file, so a refresh is written back there.
    # Set by loading them from the file or by saving them to it; never by giving tokens directly.
    _file_backed: bool = False
    # Called after every refresh with the access token and the refresh token now in force: the
    # ``on_refresh`` argument. The Streamlit integration keeps a session's renewed pair with it.
    _on_refresh: Callable[[str, str], None] | None = None
    # Renews the access token of a client that holds no refresh token, from whatever holds one
    # for it: called with the expired access token (None if there is none), returns a valid one.
    # The Streamlit integration renews a session behind the template's proxy from the proxy, so
    # that the proxy's cookie stays the only holder of the refresh token. Derived clients hold
    # tokens of their own and never get it.
    _renew_access_token: Callable[[str | None], str] | None = None
    # Whether the tokens came from SWEATSTACK_API_KEY / SWEATSTACK_REFRESH_TOKEN, which a renewed
    # refresh token cannot be written back to; and whether that has been said once.
    _tokens_from_environment: bool = False
    _warned_environment_rotation: bool = False
    # The second sentence of the error for an expired token that cannot be renewed; an
    # integration replaces it with advice that fits its setting.
    _no_refresh_hint: str = (
        "Pass refresh_token= to renew it, or sign in again with client.authenticate(force=True)."
    )

    def __init__(
        self,
        api_key: str | SecretStr | None = None,
        refresh_token: str | SecretStr | None = None,
        url: str | None = None,
        streamlit_compatible: bool = False,
        client_id: str | None = None,
        client_secret: str | SecretStr | None = None,
        skip_token_expiry_check: bool = False,
        output: FrameOutput | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        *,
        ambient_credentials: bool = True,
        on_refresh: Callable[[str, str], None] | None = None,
    ):
        """Initialize a SweatStack client.

        The access token and the refresh token always come from one source: the arguments,
        else the ``SWEATSTACK_API_KEY`` and ``SWEATSTACK_REFRESH_TOKEN`` environment
        variables, else the tokens saved on this machine by ``authenticate()``. A client given
        an access token but no refresh token therefore cannot renew it: on expiry it raises
        ``SweatStackTokenRefreshError`` rather than renew with a refresh token from elsewhere.
        Only a client whose tokens came from the saved file writes a renewed token back to it.

        Only the app a refresh token was issued to can renew it. That is the ``client_id``
        and ``client_secret`` given here; else, for tokens from the environment, the app in
        ``SWEATSTACK_CLIENT_ID`` and ``SWEATSTACK_CLIENT_SECRET``; else the SDK's own client,
        which ``authenticate()`` signs in with.

        Args:
            api_key: Optional API access token. If not provided, will check environment or storage.
            refresh_token: Optional refresh token for automatic token renewal.
            url: Optional SweatStack instance URL. Defaults to production.
            streamlit_compatible: Set to True when using in Streamlit apps.
            client_id: The client ID of the app the tokens were issued to.
            client_secret: That app's client secret, if it exchanged the sign-in code with one.
            skip_token_expiry_check: If True, skip JWT expiry validation and use the token as-is.
                Use this when token lifecycle is managed externally (e.g. by a proxy).
            output: Default container for every method that returns a collection:
                ``"pandas"``, ``"polars"``, ``"arrow"`` or ``"bytes"``. A per-call
                ``output=`` always wins; a value a method cannot produce (``"arrow"``
                or ``"bytes"`` on list endpoints) is ignored for that method. When
                ``None``, the module default from :func:`sweatstack.set_output`
                applies; failing that, time series come back in the installed
                frame library (Polars if both are installed) and lists as models.
                Only the data endpoints take ``output`` (activities, traces, tests,
                dailies and the time series); account, team, status and Portal
                methods always return models.
            timeout: Seconds to wait for a connection and for each read. Streams have no read
                timeout.
            max_retries: How often to retry a ``GET``, ``PUT`` or ``DELETE`` after a connection
                error, a timeout, or a 408, 429 or 5xx response, with exponential backoff and
                the server's ``Retry-After``. ``POST`` is never retried, since the API has no
                idempotency keys. At most 30 s of waiting per call. Use ``0`` where latency
                matters more than resilience, such as inside a web request.
            ambient_credentials: Whether the client may look for credentials in the environment
                and in the tokens saved on this machine, and save renewed tokens there. ``False``
                for a client in a server that other people sign in to: it then holds only the
                tokens you give it, and never reads or writes this machine's. The Streamlit and
                FastAPI integrations build their clients this way.
            on_refresh: Called after every renewal with the new access token and the new
                refresh token. SweatStack rotates an app's refresh token on every renewal, so an
                app that keeps its users' tokens in its own store saves both here, and builds the
                next client from the saved pair. Keep one store per user that every process
                reads and writes: a process still holding an earlier refresh token renews with a
                token SweatStack will stop accepting. Called once per renewal, also when several
                threads share the client, before the request that needed the renewal is sent.
                If it raises, that request is not sent and the exception reaches the caller; the
                client holds the new tokens either way. ``delegated_client()`` and
                ``principal_client()`` return clients with tokens of their own, and without it.

        Examples:
            ```python
            from sweatstack import Client

            client = Client(timeout=120.0, max_retries=4)  # a long batch job
            with Client(api_key="...") as client:          # closes the connection pool on exit
                client.activities.list()
            user_client = Client(  # in your own server, one per signed-in user
                api_key=access_token,
                refresh_token=refresh_token,
                ambient_credentials=False,
                on_refresh=lambda access, refresh: print("save both for this user"),
            )
            ```
        """
        if timeout <= 0:
            raise ValueError(f"timeout must be positive, got {timeout}")
        if max_retries < 0:
            raise ValueError(f"max_retries must be 0 or more, got {max_retries}")
        self._api_key: SecretStr | None = _to_secret(api_key)
        self._refresh_token: SecretStr | None = _to_secret(refresh_token)
        self._client_secret: SecretStr | None = _to_secret(client_secret)
        self.url = url
        self.streamlit_compatible = streamlit_compatible
        self.skip_token_expiry_check = skip_token_expiry_check
        self.output = _frames.check_frame_output(output)
        self._client_id = client_id or None
        self.timeout = timeout
        self.max_retries = max_retries
        self.ambient_credentials = ambient_credentials
        self._on_refresh = on_refresh

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Closes the client's connection pool. The client opens a new one if used again.

        Call this, or use the client as a context manager, to release connections at a known
        point, for example in a worker that creates many clients.

        Examples:
            ```python
            from sweatstack import Client

            client = Client()
            client.activities.list()
            client.close()
            ```
        """
        built = self.__dict__.pop("_pool_entry", None)
        if built is not None:
            built[1].close()

    def __getattr__(self, name: str) -> Any:
        # Only reached when normal lookup fails: names a removed method's replacement.
        raise _renames.attribute_error(f"{type(self).__name__!r} object", name, prefix="client")

    # -------------------------------------------------------------------------
    # Resources: one per URL segment after /api/v1/ (plan 009, R1)
    # -------------------------------------------------------------------------

    @cached_property
    def activities(self) -> Activities:
        """Activities, their time series and analyses: ``/api/v1/activities/...``."""
        return Activities(self)

    @cached_property
    def traces(self) -> Traces:
        """Traces (point measurements such as lactate): ``/api/v1/traces/...``."""
        return Traces(self)

    @cached_property
    def tests(self) -> Tests:
        """Tests (fitness assessments): ``/api/v1/tests/...``."""
        return Tests(self)

    @cached_property
    def dailies(self) -> Dailies:
        """Daily measures (body mass, HRV, ...): ``/api/v1/dailies/...``."""
        return Dailies(self)

    @cached_property
    def sources(self) -> Sources:
        """Uploaded and synced files, and the activities made from them: ``/api/v1/sources/...``."""
        return Sources(self)

    @cached_property
    def profile(self) -> Profile:
        """The user the client acts as: ``/api/v1/profile/...``."""
        return Profile(self)

    @cached_property
    def users(self) -> Users:
        """The users you can access, and managed users: ``/api/v1/users/...``."""
        return Users(self)

    @cached_property
    def teams(self) -> Teams:
        """Teams: ``/api/v1/teams/...``."""
        return Teams(self)

    @cached_property
    def portal(self) -> Portal:
        """The SweatStack Portal (beta): ``/api/v1/portal/...``."""
        return Portal(self)

    @cached_property
    def oauth(self) -> OAuth:
        """OAuth2 and OpenID Connect: ``/oauth/...`` and ``/api/v1/oauth/...``."""
        return OAuth(self)

    # -------------------------------------------------------------------------
    # Credentials
    # -------------------------------------------------------------------------

    # A client's access token and refresh token come from one source: the arguments and the
    # setters, else the environment, else the token file. The halves are never combined across
    # sources, so a client given only an access token never renews with a refresh token that
    # another client saved on this machine, and a bare client in a server never becomes the
    # user who refreshed last. Only a file-backed client writes the file.
    #
    # A refresh token can only be renewed by the app it was issued to, with that app's secret
    # if it has one. The file holds what authenticate() saved, issued to the SDK's own client.
    # A pair in the environment may come from any app, so that app travels with it as
    # SWEATSTACK_CLIENT_ID and SWEATSTACK_CLIENT_SECRET. It belongs to that refresh token: it
    # never applies to a pair from elsewhere, and is dropped when the refresh token is replaced
    # (a new sign-in). App credentials given to the client always win.

    def _resolve_credentials(self) -> tuple[str | None, str | None]:
        """The access token and the refresh token, as a pair from one source.

        A client without tokens of its own loads both from the first ambient source that has
        either, and keeps them, so the environment and the file are read at most once. Finding
        nothing is not remembered: a client created before the environment is set, or before
        ``authenticate()``, finds credentials on its next use.
        """
        if self._api_key is None and self._refresh_token is None and self.ambient_credentials:
            for load, file_backed in (
                (self._load_environment_tokens, False),
                (self._load_persistent_tokens, True),
            ):
                access_token, refresh_token = load()
                if access_token is not None or refresh_token is not None:
                    self._api_key = _to_secret(access_token)
                    self._refresh_token = _to_secret(refresh_token)
                    self._file_backed = file_backed
                    if not file_backed:
                        self._environment_app = self._load_environment_app()
                        self._tokens_from_environment = refresh_token is not None
                    break
        return (
            self._api_key.get_secret_value() if self._api_key is not None else None,
            self._refresh_token.get_secret_value() if self._refresh_token is not None else None,
        )

    @staticmethod
    def _load_environment_tokens() -> tuple[str | None, str | None]:
        return os.getenv("SWEATSTACK_API_KEY"), os.getenv("SWEATSTACK_REFRESH_TOKEN")

    @staticmethod
    def _load_environment_app() -> tuple[str, SecretStr | None] | None:
        client_id = os.getenv("SWEATSTACK_CLIENT_ID")
        if not client_id:
            return None
        return client_id, _to_secret(os.getenv("SWEATSTACK_CLIENT_SECRET") or None)

    def _app(self) -> tuple[str, SecretStr | None]:
        """The client ID and secret of the app that renews this client's tokens.

        A given client ID wins, and a given secret too. Otherwise a pair from the environment
        is renewed by the app the environment names, and any other pair by the SDK's own
        client, which has no secret.
        """
        self._resolve_credentials()
        if (app := self._renewing_environment_app()) is not None:
            client_id, client_secret = app
            return client_id, self._client_secret or client_secret
        return self._client_id or OAUTH2_CLIENT_ID, self._client_secret

    def _renewing_environment_app(self) -> tuple[str, SecretStr | None] | None:
        """The environment's app, when it is the one that renews this client's tokens."""
        return self._environment_app if self._client_id is None else None

    def _do_token_refresh(self, refresh_token: str) -> TokenResponse:
        """Exchange the refresh token for a new access token.

        Raises:
            SweatStackTokenRefreshError: If the refresh request fails.
        """
        client_id, client_secret = self._app()
        with self._http_client(skip_token_check=True) as client:
            response = client.post(
                "/api/v1/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret.get_secret_value() if client_secret else None,
                },
            )

            try:
                self._raise_for_status(response)
            except SweatStackAPIError as e:
                message = f"Token refresh request failed: {e}"
                refused = isinstance(e, (SweatStackAuthError, SweatStackBadRequestError))
                if refused and self._renewing_environment_app() is not None:
                    message += (
                        " The tokens came from the environment, so they were renewed with the "
                        f"app in SWEATSTACK_CLIENT_ID ({client_id}), which works only for tokens "
                        "that app issued. If authenticate() issued them, unset "
                        "SWEATSTACK_CLIENT_ID and SWEATSTACK_CLIENT_SECRET for this process."
                    )
                raise SweatStackTokenRefreshError(message) from e

            return TokenResponse.model_validate(response.json())

    def _refresh_if_expired(self, access_token: str | None, refresh_token: str | None) -> str:
        """A valid access token: the given one, or a renewed one when it is missing or expired.

        After a renewal the client holds the new access token, and the new refresh token if the
        response rotated it; a file-backed client writes the pair to the file, and
        ``on_refresh`` is told. A client without a refresh token renews through
        ``_renew_access_token`` when it has one, and only holds the new access token.

        Raises:
            SweatStackTokenRefreshError: If the token is expired and cannot be renewed.
        """
        if access_token is not None and not _is_expired(access_token):
            return access_token

        if refresh_token is None:
            if self._renew_access_token is not None:
                return self._renew_without_refresh_token(access_token, self._renew_access_token)
            raise SweatStackTokenRefreshError(
                "The access token expired and this client has no refresh token to renew it. "
                + self._no_refresh_hint
            )

        with self._refresh_lock():
            current = self._renewed_meanwhile(access_token)
            if current is not None:
                return current
            tokens = self._do_token_refresh(refresh_token)
            self._api_key = SecretStr(tokens.access_token)
            if tokens.refresh_token is not None:
                if tokens.refresh_token != refresh_token:
                    self._warn_if_rotation_is_lost()
                refresh_token = tokens.refresh_token
                self._refresh_token = SecretStr(refresh_token)
            if self._file_backed:
                self._save_tokens(tokens.access_token, refresh_token)
            if self._on_refresh is not None:
                self._on_refresh(tokens.access_token, refresh_token)
        logger.debug("Refreshed the access token")
        return tokens.access_token

    def _refresh_lock(self) -> threading.Lock:
        """One renewal at a time per client.

        Threads sharing a client would otherwise all renew, and with rotating refresh tokens all
        but the first would fail.
        """
        return self.__dict__.setdefault("_refresh_lock_instance", threading.Lock())

    def _renewed_meanwhile(self, access_token: str | None) -> str | None:
        """The access token another thread renewed while this one waited for the lock, if any."""
        current = self._api_key.get_secret_value() if self._api_key else None
        if current is not None and current != access_token and not _is_expired(current):
            return current
        return None

    def _renew_without_refresh_token(
        self, access_token: str | None, renew: Callable[[str | None], str]
    ) -> str:
        """Renew through ``_renew_access_token``; the client then holds only the new access token.

        Raises:
            SweatStackTokenRefreshError: If ``renew`` does, or returns a token that has expired.
        """
        with self._refresh_lock():
            current = self._renewed_meanwhile(access_token)
            if current is not None:
                return current
            renewed = renew(access_token)
            if _is_expired(renewed):
                raise SweatStackTokenRefreshError(
                    "The renewed access token has already expired. " + self._no_refresh_hint
                )
            self._api_key = SecretStr(renewed)
        logger.debug("Renewed the access token")
        return renewed

    def _warn_if_rotation_is_lost(self) -> None:
        """Say once that a rotated refresh token from the environment cannot be kept."""
        if (
            not self._tokens_from_environment
            or self._on_refresh is not None
            or self._warned_environment_rotation
        ):
            return
        self._warned_environment_rotation = True
        _warn_at_caller(
            "SweatStack rotated the refresh token from SWEATSTACK_REFRESH_TOKEN. This process "
            "keeps the new one, but the variable still holds the old one, which SweatStack will "
            "stop accepting. Pass on_refresh= to save the new token; or unset "
            "SWEATSTACK_API_KEY and SWEATSTACK_REFRESH_TOKEN and sign in once with "
            "client.authenticate() to keep tokens on this machine; or give a short job an "
            "access token only.",
            UserWarning,
        )

    @property
    def api_key(self) -> SecretStr | None:
        """The current API access token, renewed when it has expired.

        See ``Client`` for where the tokens come from.

        Returns:
            SecretStr containing the access token, or None if not authenticated.

        Raises:
            SweatStackTokenRefreshError: If the token is expired and cannot be renewed.
        """
        access_token, refresh_token = self._resolve_credentials()

        if access_token is None and refresh_token is None:
            return None

        if self.skip_token_expiry_check and access_token is not None:
            return SecretStr(access_token)

        return SecretStr(self._refresh_if_expired(access_token, refresh_token))

    @api_key.setter
    def api_key(self, value: str | SecretStr | None):
        self._api_key = _to_secret(value)

    @property
    def refresh_token(self) -> SecretStr | None:
        """The refresh token used for automatic token renewal.

        See ``Client`` for where the tokens come from.

        Returns a SecretStr to prevent accidental logging of the token.
        Use .get_secret_value() to get the actual token string.
        """
        _, refresh_token = self._resolve_credentials()
        return _to_secret(refresh_token)

    @refresh_token.setter
    def refresh_token(self, value: str | SecretStr | None):
        self._refresh_token = _to_secret(value)
        self._environment_app = None  # that app issued the environment's token, not this one
        self._tokens_from_environment = False

    @property
    def client_id(self) -> str:
        """The client ID of the app that renews this client's tokens.

        See ``Client`` for which app that is.
        """
        return self._app()[0]

    @client_id.setter
    def client_id(self, value: str | None):
        self._client_id = value or None

    @property
    def client_secret(self) -> SecretStr | None:
        """The client secret of the app that renews this client's tokens, if it has one.

        Returns a SecretStr to prevent accidental logging of the secret.
        Use .get_secret_value() to get the actual secret string.
        """
        return self._app()[1]

    @client_secret.setter
    def client_secret(self, value: str | SecretStr | None):
        self._client_secret = _to_secret(value)

    @property
    def url(self) -> str:
        """The SweatStack instance URL: the constructor's ``url``, else ``SWEATSTACK_URL``,
        else production. A non-default instance usually needs its own ``client_id`` too.
        """
        if self._url is not None:
            return self._url

        if env_url := os.getenv("SWEATSTACK_URL"):
            return env_url

        return DEFAULT_URL

    @url.setter
    def url(self, value: str | None):
        self._url = value

    # -------------------------------------------------------------------------
    # Token storage
    # -------------------------------------------------------------------------

    def _get_token_file_path(self) -> Path:
        """Get the path to the token storage file."""
        return Path(user_data_dir("SweatStack", "SweatStack")) / "tokens.json"

    def _save_tokens(self, access_token: str, refresh_token: str | None) -> None:
        """Save the tokens to the user data directory, readable by the user only.

        The client is file-backed from then on: a renewed token is written back here.

        Raises:
            ValueError: If the client was built with ``ambient_credentials=False``.
        """
        if not self.ambient_credentials:
            raise ValueError(
                "This client never uses the tokens saved on this machine "
                "(ambient_credentials=False), so it cannot save any; pass persist=False."
            )
        token_file = self._get_token_file_path()
        token_file.parent.mkdir(parents=True, exist_ok=True)
        with open(token_file, "w") as f:
            json.dump({"access_token": access_token, "refresh_token": refresh_token}, f, indent=2)
        token_file.chmod(0o600)
        self._file_backed = True

    def _load_persistent_tokens(self) -> tuple[str | None, str | None]:
        """Load tokens from the user data directory."""
        token_file = self._get_token_file_path()

        if not token_file.exists():
            return None, None

        try:
            with open(token_file) as f:
                token_data = json.load(f)
            return token_data.get("access_token"), token_data.get("refresh_token")
        except (json.JSONDecodeError, FileNotFoundError, KeyError):
            return None, None

    # -------------------------------------------------------------------------
    # Signing in
    # -------------------------------------------------------------------------

    def authenticate(self, force: bool = False, persist: bool = True) -> None:
        """Signs the client in, opening the browser only when no saved credentials exist.

        Looks for credentials in order: this client, the ``SWEATSTACK_API_KEY`` and
        ``SWEATSTACK_REFRESH_TOKEN`` environment variables, then the tokens saved by an earlier
        sign-in on this machine. Opens the browser for a SweatStack sign-in only when none are
        found, or when ``force=True``.

        In headless environments, set the environment variables instead of calling this, with
        ``SWEATSTACK_CLIENT_ID`` and ``SWEATSTACK_CLIENT_SECRET`` when your own app issued the
        tokens.

        Args:
            force: Sign in again even if credentials exist.
            persist: Save new tokens on this machine for later sessions.

        Raises:
            ValueError: If ``persist`` is set on a client built with ``ambient_credentials=False``.
            Exception: If the browser sign-in fails or times out.

        Examples:
            ```python
            from sweatstack import Client

            client = Client()
            client.authenticate()            # opens the browser only if needed
            client.authenticate(force=True)  # sign in again, e.g. as another user
            ```
        """
        if persist and not self.ambient_credentials:
            raise ValueError(
                "This client never uses the tokens saved on this machine "
                "(ambient_credentials=False), so it cannot save any; pass persist=False."
            )
        if not force:
            access_token, refresh_token = self._resolve_credentials()
            if access_token is not None or refresh_token is not None:
                return

        self._open_browser_oauth(persist=persist)

    def _open_browser_oauth(self, persist: bool = True) -> None:
        """Sign in through the browser: PKCE, a local callback server, then the code exchange."""

        class AuthHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass  # silence the default request logging

            def do_GET(self):
                params = parse_qs(urlparse(self.path).query)
                self.server.code = params.get("code", [None])[0]  # ty: ignore[unresolved-attribute]  # stashed on the server for the caller
                self.send_response(200)
                self.send_header("Content-type", "text/html")
                self.end_headers()
                self.wfile.write(AUTH_SUCCESSFUL_RESPONSE.encode())
                self.server.server_close()

        code_verifier, code_challenge = self.oauth.generate_pkce_params()

        while True:
            port = random.randint(8000, 9000)
            try:
                server = HTTPServer(("localhost", port), AuthHandler)
                break
            except OSError:
                continue

        authorization_url = self.oauth.authorization_url(
            client_id=OAUTH2_CLIENT_ID,
            redirect_uri=f"http://localhost:{port}",
            code_challenge=code_challenge,
            scope=DEFAULT_SCOPE,
        )

        webbrowser.open(authorization_url)

        print(f"Waiting for authorization... (listening on port {port})")
        print(f"If not redirected, open the following URL in your browser: {authorization_url}")
        print("")

        server.timeout = 30
        try:
            server.handle_request()
        except TimeoutError:
            raise Exception(
                "SweatStack Python login timed out after 30 seconds. Please try again."
            ) from None

        code = getattr(server, "code", None)
        if code is None:
            raise Exception("SweatStack Python authentication failed. Please try again.")
        try:
            self.oauth.exchange_code(
                code, client_id=OAUTH2_CLIENT_ID, code_verifier=code_verifier, persist=persist
            )
        except Exception as e:
            raise Exception("SweatStack Python authentication failed. Please try again.") from e
        print("SweatStack Python authentication successful.")

    # -------------------------------------------------------------------------
    # Acting as another user
    # -------------------------------------------------------------------------

    def delegated_client(self, user: str | UserSummary, *, team_id: str | None = None) -> Client:
        """Returns a new client that acts as another user. This client is left unchanged.

        Endpoint: ``POST /api/v1/oauth/delegated-token``

        Args:
            user: The user's ID, or a UserSummary from ``client.users.list()`` or
                ``client.teams.users(team_id)``.
            team_id: Delegate through this team's access instead of a direct share.

        Returns:
            Client: A client acting as ``user``, with this client's settings.

        Raises:
            SweatStackAuthError: If you have no access to this user (or not via this team).
            SweatStackAPIError: If the API request fails for any other reason.

        Examples:
            ```python
            from sweatstack import Client

            coach = Client()
            for athlete in coach.users.list(include_managed=False):
                athlete_client = coach.delegated_client(athlete)
                print(athlete.display_name, athlete_client.activities.latest())
            ```
        """
        body: dict[str, Any] = {"sub": user.id if isinstance(user, UserSummary) else user}
        if team_id is not None:
            body["team_id"] = team_id
        tokens = self._request("post", "/api/v1/oauth/delegated-token", json=body).json()
        return self._with_tokens(tokens)

    def principal_client(self) -> Client:
        """Returns a new client that acts as the signed-in user, also from a delegated client.

        Endpoint: ``GET /api/v1/oauth/principal-token``

        Returns:
            Client: A client acting as the principal user, with this client's settings.

        Raises:
            SweatStackAuthError: If the current token cannot resolve a principal (e.g. a
                delegated session that has expired).
            SweatStackAPIError: If the API request fails for any other reason.

        Examples:
            ```python
            from sweatstack import Client

            client = Client()
            athlete_client = client.delegated_client("usr_carla")
            coach_client = athlete_client.principal_client()
            ```
        """
        tokens = self._request("get", "/api/v1/oauth/principal-token").json()
        return self._with_tokens(tokens)

    def _with_tokens(self, tokens: dict[str, Any]) -> Client:
        """A new client with these tokens and this client's settings.

        The tokens were issued to this client's app, so the new client renews them with it.
        """
        client_id, client_secret = self._app()
        return self.__class__(
            api_key=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            url=self._url,
            streamlit_compatible=self.streamlit_compatible,
            client_id=client_id,
            client_secret=client_secret,
            output=self.output,
            timeout=self.timeout,
            max_retries=self.max_retries,
            ambient_credentials=self.ambient_credentials,
        )

    def whoami(self) -> UserSummary:
        """Returns the user this client acts as.

        Reads the user ID from the access token and finds it among ``client.users.list()``, so
        it works on a principal and a delegated client alike and needs no ``profile`` scope
        (unlike ``client.oauth.userinfo()``).

        Returns:
            UserSummary: The user this client acts as.

        Raises:
            ValueError: If the client is not signed in, or the user cannot be found.
            SweatStackAPIError: If the API request fails.

        Examples:
            ```python
            from sweatstack import Client

            client = Client()
            print(client.whoami().display_name)
            ```
        """
        user_id = self._get_user_id_from_token()
        for user in self.users.list():
            if user.id == user_id:
                return user
        raise ValueError(f"User {user_id} is not among the users this client can access")

    def _get_user_id_from_token(self) -> str:
        """The ``sub`` claim of the access token."""
        api_key = self.api_key
        if not api_key:
            raise ValueError("Not authenticated. Call client.authenticate() first.")
        try:
            user_id = decode_jwt_body(api_key.get_secret_value()).get("sub")
        except Exception as e:
            raise ValueError(f"Invalid authentication token: {e}") from e
        if not user_id:
            raise ValueError("Invalid authentication token: no user ID")
        return user_id

    # -------------------------------------------------------------------------
    # Local cache
    # -------------------------------------------------------------------------

    def _cache_enabled(self) -> bool:
        """Whether :func:`enable_cache` was called."""
        return _cache_config is not None

    def _log_cache_error(self, operation: str, error: Exception) -> None:
        """Log cache operation errors with context."""
        try:
            cache_dir = str(self._get_cache_dir())
        except Exception:
            cache_dir = "unknown"
        logger.warning(f"Failed to {operation} cache. Cache directory: {cache_dir}. Error: {error}")

    def _get_cache_dir(self) -> Path:
        """Get cache directory for current user."""
        user_id = self._get_user_id_from_token()

        if _cache_config and _cache_config.get("path"):
            cache_dir = Path(_cache_config["path"]) / user_id
        else:
            cache_dir = Path(user_cache_dir("SweatStack", "SweatStack")) / user_id

        cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return cache_dir

    def _generate_cache_key(self, namespace: str, **params) -> str:
        """Generate a cache key for the given namespace and parameters."""
        normalized_params = {}

        for key, value in params.items():
            if value is None:
                continue
            elif isinstance(value, list):
                normalized_params[key] = sorted(
                    [v.value if hasattr(v, "value") else str(v) for v in value]
                )
            elif hasattr(value, "value"):
                normalized_params[key] = value.value
            elif isinstance(value, (date, datetime)):
                normalized_params[key] = value.isoformat()
            else:
                normalized_params[key] = str(value)

        cache_data = f"{namespace}:{json.dumps(normalized_params, sort_keys=True)}"
        return hashlib.sha256(cache_data.encode()).hexdigest()[:16]

    def _read_cache(self, namespace: str, cache_key: str) -> tuple[bytes, str | None] | None:
        """A cached response as ``(content, attribution)``, or None on a miss.

        An entry is the body plus its ``.attribution`` file (empty when the response had no
        attribution header). A body without that file, as SDKs before 0.100 cached it, is a
        miss: the old entry cannot say whether its data came from a platform.
        """
        try:
            stem = self._get_cache_dir() / f"{namespace}-{cache_key}"
            body, line = stem.with_suffix(".parquet"), stem.with_suffix(".attribution")
            if body.exists() and line.exists():
                return body.read_bytes(), line.read_text(encoding="utf-8") or None
        except Exception as e:
            self._log_cache_error("read", e)
        return None

    def _write_cache(
        self, namespace: str, cache_key: str, content: bytes, attribution: str | None
    ) -> None:
        """Cache a response's body and its attribution line, the line last so that an
        interrupted write leaves a miss rather than an entry without its line."""
        try:
            stem = self._get_cache_dir() / f"{namespace}-{cache_key}"
            stem.with_suffix(".parquet").write_bytes(content)
            stem.with_suffix(".attribution").write_text(attribution or "", encoding="utf-8")
        except Exception as e:
            self._log_cache_error("write", e)

    def clear_cache(self) -> None:
        """Deletes everything :func:`sweatstack.enable_cache` cached for the current user.

        Examples:
            ```python
            from sweatstack import Client

            client = Client()
            client.clear_cache()
            ```
        """
        try:
            cache_dir = self._get_cache_dir()
            if cache_dir.exists():
                shutil.rmtree(cache_dir)
        except Exception as e:
            self._log_cache_error("clear", e)

    # -------------------------------------------------------------------------
    # Transport: the internal API the resources use
    # -------------------------------------------------------------------------

    def _pool(self) -> httpx2.Client:
        """The client's connection pool, created on first use and kept for its lifetime.

        Rebuilt if ``url`` changes. Authorization is per request (see ``_http_client``), so the
        pool itself holds no credentials.
        """
        url = self.url
        built = self.__dict__.get("_pool_entry")
        if built is not None and built[0] == url:
            return built[1]
        pool = httpx2.Client(
            base_url=url,
            headers={"User-Agent": USER_AGENT},
            timeout=self.timeout,
        )
        self.__dict__["_pool_entry"] = (url, pool)
        if built is not None:
            built[1].close()
        return pool

    @contextlib.contextmanager
    def _http_client(
        self, skip_token_check: bool = False, *, auth: bool = True
    ) -> Iterator[_transport.Session]:
        """A request scope on the client's connection pool, with the right Authorization header.

        Transport-level errors (DNS, timeouts, connection refused) are re-raised as
        SweatStackConnectionError so consumers never see the HTTP library's types.

        Args:
            skip_token_check: Use the raw token without the expiry check (used during
                refresh, to avoid recursion).
            auth: If False, send no Authorization header and never load or refresh a token.
                For the token exchange, which authenticates with the app's own credentials in
                the body, so a user's bearer is never sent where it is not needed.
        """
        headers = httpx2.Headers({"User-Agent": USER_AGENT})
        if not auth:
            token = None
        elif skip_token_check:
            token = self._api_key
        else:
            token = self.api_key  # may refresh

        if token:
            headers["Authorization"] = f"Bearer {token.get_secret_value()}"

        try:
            yield _transport.Session(self._pool(), headers, self.timeout)
        except httpx2.HTTPError as exc:
            raise SweatStackConnectionError(str(exc)) from exc

    def _request(
        self,
        method: Literal["get", "post", "put", "delete"],
        path: str,
        *,
        auth: bool = True,
        **kwargs: Any,
    ) -> httpx2.Response:
        """Send one request, retrying when safe, and raise the typed exception for an error status.

        Every resource method that makes a single request goes through here. Retries follow
        ``_transport.wait_before_retry``: ``GET``, ``PUT`` and ``DELETE`` only, at most
        ``max_retries`` times and 30 s of waiting in total.
        """
        attempt = 0
        waited = 0.0
        while True:
            try:
                with self._http_client(auth=auth) as http:
                    response = getattr(http, method)(url=path, **kwargs)
            except SweatStackConnectionError as error:
                wait = _transport.wait_before_retry(method, attempt, self.max_retries, waited)
                if wait is None:
                    raise
                logger.debug(
                    "Retrying %s %s in %.1fs after %s (retry %d)",
                    method.upper(),
                    path,
                    wait,
                    error,
                    attempt + 1,
                )
            else:
                if method == "delete" and attempt > 0 and response.status_code == 404:
                    return response  # an earlier attempt deleted it; the response was lost
                wait = _transport.wait_before_retry(
                    method, attempt, self.max_retries, waited, response
                )
                if response.is_success or wait is None:
                    self._raise_for_status(response)
                    return response
                logger.debug(
                    "Retrying %s %s in %.1fs after HTTP %d, request ID %s (retry %d)",
                    method.upper(),
                    path,
                    wait,
                    response.status_code,
                    response.headers.get("x-request-id"),
                    attempt + 1,
                )
            time.sleep(wait)
            waited += wait
            attempt += 1

    def _raise_for_status(self, response: httpx2.Response) -> None:
        if response.is_success:
            return

        status = response.status_code
        common: dict[str, Any] = dict(
            status_code=status,
            url=str(response.request.url),
            method=response.request.method,
            request_id=response.headers.get("x-request-id"),
            body=self._parse_error_body(response),
        )

        if status in (401, 403):
            raise SweatStackAuthError(**common)
        if status == 404:
            raise SweatStackNotFoundError(**common)
        if status == 429:
            retry_after = int(response.headers.get("retry-after", "0")) or None
            raise SweatStackRateLimitError(retry_after=retry_after, **common)
        if 400 <= status < 500:
            raise SweatStackBadRequestError(**common)
        if 500 <= status < 600:
            raise SweatStackServerError(**common)
        raise SweatStackAPIError(**common)

    @staticmethod
    def _parse_error_body(response: httpx2.Response) -> dict | str | None:
        try:
            return response.json()
        except Exception:
            text = response.text
            return text if text else None

    def _enums_to_strings(self, values: list[Any]) -> list[str]:
        out = []
        for value in values:
            if isinstance(value, Sport):
                out.append(str(value))  # OST Sport -> canonical wire string
            elif isinstance(value, Enum):
                out.append(value.value)
            else:
                out.append(value)
        return out

    @staticmethod
    def _require_aware(value: datetime, param: str) -> datetime:
        """Guard a timestamp sent to the API: it must carry an explicit UTC offset.

        The API stores each timestamp as an absolute instant paired with its local offset,
        so it rejects naive datetimes with HTTP 422, and a naive filter instant is ambiguous.
        Failing fast names the argument.

        Raises:
            TypeError: If ``value`` is a ``date`` or anything else that is not a ``datetime``.
            ValueError: If ``value`` is timezone-naive.
        """
        if not isinstance(value, datetime):
            raise TypeError(
                f"{param} must be a timezone-aware datetime; got {type(value).__name__} "
                f"{value!r}. Pass e.g. datetime(2026, 5, 1, tzinfo=timezone.utc)."
            )
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError(
                f"{param} must be timezone-aware; got naive {value!r}. "
                f"Attach a zone, e.g. datetime(..., tzinfo=ZoneInfo('Europe/Amsterdam')) "
                f"or datetime.now(timezone.utc)."
            )
        return value

    def _read_frame(self, content: bytes, output: str | None, attribution: str | None) -> Any:
        """Every parquet response becomes a frame through here.

        ``attribution`` is the response's ``SweatStack-Attribution`` header. It goes in the
        frame's own metadata where the container has one, under ``attribution`` in pandas
        ``attrs`` and ``b"attribution"`` in the Arrow schema metadata, and only when present, so
        a missing key means what a missing header means: nothing came from a platform. Polars
        frames carry no metadata, and bytes are the body as sent.
        """
        output = (
            _frames.resolve_output(output, self.output, allowed=_frames.PARQUET_OUTPUTS)
            or _frames.installed_frame_output()
        )
        if output == "bytes":
            return content
        if output == "polars":
            return _frames.parquet_to_polars(content)
        if output == "arrow":
            table = _frames.parquet_to_arrow(content)
            if attribution is None:
                return table
            metadata = {**(table.schema.metadata or {}), b"attribution": attribution.encode()}
            return table.replace_schema_metadata(metadata)
        df = _frames.parquet_to_pandas(content)
        if self.streamlit_compatible:
            df = make_dataframe_streamlit_compatible(df)
        if attribution is not None:
            df.attrs["attribution"] = attribution
        return df

    @staticmethod
    def _attribution(response: httpx2.Response) -> str | None:
        """The line to show next to a parquet response's data, from its header."""
        return response.headers.get(ATTRIBUTION_HEADER)

    def _frame_from_models(
        self,
        models: list,
        model: type,
        output: str | None,
        *,
        flatten: tuple[str, ...] = (),
    ) -> Any:
        """Every list-of-models response becomes a frame (or stays a list) through here."""
        output = (
            _frames.resolve_output(output, self.output, allowed=_frames.LIST_OUTPUTS) or "models"
        )
        if output == "models":
            return models
        if output == "arrow":
            return _frames.models_to_arrow(models, model)
        if output == "polars":
            return _frames.models_to_polars(models, model)
        df = _frames.models_to_pandas(models, model, flatten=flatten)
        if self.streamlit_compatible:
            df = make_dataframe_streamlit_compatible(df)
        return df


# -----------------------------------------------------------------------------
# The module-level interface: one shared client, for scripts and notebooks
# -----------------------------------------------------------------------------

_default_client = Client()

RESOURCES = tuple(
    sorted(name for name, obj in vars(Client).items() if isinstance(obj, cached_property))
)
"""The resource attributes of ``Client``, mirrored at module level (``sweatstack.activities``)."""


def _generate_singleton_methods() -> list[str]:
    """Expose every public ``Client`` method as a module-level function on the default client.

    Discovery is automatic, so ``sweatstack.authenticate()`` always reaches the same surface
    as ``Client().authenticate()``, with no hand-maintained list to drift.

    Returns:
        The sorted names of the generated functions. Fed into ``__all__``.
    """

    def create_singleton_method(method_name: str):
        bound_method = getattr(_default_client, method_name)

        @wraps(bound_method)
        def singleton_method(*args: Any, **kwargs: Any) -> Any:
            return bound_method(*args, **kwargs)

        singleton_method.__annotations__ = dict(getattr(Client, method_name).__annotations__)
        return singleton_method

    names = sorted(
        name for name, obj in getmembers(Client) if not name.startswith("_") and isfunction(obj)
    )
    for name in names:
        globals()[name] = create_singleton_method(name)
    return names


_SINGLETON_METHODS = _generate_singleton_methods()

for _name in RESOURCES:
    globals()[_name] = getattr(_default_client, _name)


# Public surface. Wildcard imports from this module are well-defined.
# Schemas are re-exported here (instead of from .schemas directly) so that
# `from sweatstack import TraceDetails` works alongside the singletons.
__all__ = sorted(
    [
        "Client",
        "enable_cache",
        "set_output",
        # Schemas / enums re-exported from .schemas — keep in sync with the
        # `from .schemas import (...)` block at the top of this file.
        "AccountStatusResponse",
        "ActivityDetails",
        "ActivitySummary",
        "ApplicationMemberRole",
        "AuthorizedTeamResponse",
        "BackfillStatus",
        "Capability",
        "CapabilityStatus",
        "DailyMeasure",
        "DailyResponse",
        "IssueStatus",
        "Marker",
        "Metric",
        "Modifier",
        "PortalDestination",
        "PortalSessionResponse",
        "Scope",
        "SourceError",
        "SourceResponse",
        "SourceStatus",
        "Sport",
        "StatusIssueCode",
        "StatusIssueResponse",
        "TeamResponse",
        "TestDetails",
        "TestResults",
        "TestSummary",
        "TokenResponse",
        "TraceDetails",
        "TraceResolution",
        "UserInfoResponse",
        "UserResponse",
        "UserSummary",
        "WriterKind",
        *_SINGLETON_METHODS,
        *RESOURCES,
    ]
)
