"""``client.sources``: ``/api/v1/sources/...``, the files activities are made from."""

from __future__ import annotations

import builtins
from datetime import datetime
from typing import Any

from ..schemas import SourceResponse, SourceStatus, WriterKind
from ._base import Resource

_PAGE_SIZE = 50  # the endpoint's default page size, the only one its contract promises


class Sources(Resource):
    """Sources: the files uploaded or synced for a user, and the activities made from them.

    Every activity carries the ``source_id`` of the file it was made from, and one file can
    make several activities. Activities are deleted with their source:
    ``client.sources.delete(activity.source_id)``.
    """

    def list(
        self,
        *,
        status: SourceStatus | str | None = None,
        writer: WriterKind | str | None = None,
        platform: str | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> builtins.list[SourceResponse]:
        """Lists the user's sources, newest first.

        Endpoint: ``GET /api/v1/sources``

        ``status`` filters on the stored status. A source still processing after 30 minutes
        reads as ``"failed"`` with error code ``processing_timeout``, and still matches
        ``status="processing"``: that is how you find the uploads that never finished.

        Args:
            status: Only sources with this status: ``"processing"``, ``"processed"`` or
                ``"failed"``.
            writer: Only sources written by ``"athlete"``, ``"application"`` or
                ``"sweatstack"`` (SweatStack's own sync of a connected platform).
            platform: Only sources from this platform: ``"garmin_connect"``, ``"strava"``, ...
            created_after: Only sources created after this instant. Must be timezone-aware.
            created_before: Only sources created before this instant. Must be timezone-aware.
            limit: How many sources to return. The client pages through the endpoint until it
                has this many or there are no more.
            offset: How many of the newest matching sources to skip.

        Returns:
            list[SourceResponse]: Each with its ``status``, ``error``, ``activity_ids``, who
            wrote it and where it came from.

        Raises:
            TypeError: If ``created_after`` or ``created_before`` is a ``date``, not a
                ``datetime``.
            ValueError: If ``created_after`` or ``created_before`` is timezone-naive.
            SweatStackAPIError: If the API request fails.

        Examples:
            ```python
            from datetime import datetime, timedelta, timezone

            from sweatstack import Client

            client = Client()
            yesterday = datetime.now(timezone.utc) - timedelta(days=1)
            stuck = client.sources.list(status="processing", created_after=yesterday)
            ```
        """
        params: dict[str, Any] = {}
        if status is not None:
            params["status"] = self._client._enums_to_strings([status])[0]
        if writer is not None:
            params["writer"] = self._client._enums_to_strings([writer])[0]
        if platform is not None:
            params["platform"] = platform
        if created_after is not None:
            params["created_after"] = self._client._require_aware(
                created_after, "created_after"
            ).isoformat()
        if created_before is not None:
            params["created_before"] = self._client._require_aware(
                created_before, "created_before"
            ).isoformat()
        return list(
            self._paginate(
                "/api/v1/sources",
                params,
                SourceResponse,
                page_size=_PAGE_SIZE,
                limit=limit,
                offset=offset,
            )
        )

    def retrieve(self, source_id: str) -> SourceResponse:
        """Retrieves a source: how its processing went, and the activities made from it.

        Endpoint: ``GET /api/v1/sources/{source_id}``

        Use it to follow an upload until ``status`` is ``"processed"`` (with ``activity_ids``)
        or ``"failed"`` (with ``error``), and to see which activities an activity's
        ``source_id`` shares its file with.

        Args:
            source_id: The source's ID, as returned by ``activities.upload()`` or as an
                activity's ``source_id``.

        Returns:
            SourceResponse: The source, with its ``status``, ``error`` and ``activity_ids``.

        Raises:
            SweatStackNotFoundError: If the source does not exist or the user can't see it.
            SweatStackAPIError: If the API request fails for any other reason.

        Examples:
            ```python
            from sweatstack import Client

            client = Client()
            activity = client.activities.latest()
            source = client.sources.retrieve(activity.source_id)
            print(source.filename, source.activity_ids)
            ```
        """
        response = self._client._request("get", f"/api/v1/sources/{source_id}")
        return SourceResponse.model_validate(response.json())

    def delete(self, source_id: str) -> None:
        """Deletes a source and every activity made from it.

        Endpoint: ``DELETE /api/v1/sources/{source_id}``

        This is how an activity is deleted: there is no endpoint for a single activity. One
        file can make several activities, and all of them are deleted, permanently: retrieve
        the source first and check its ``activity_ids``. Each deleted activity fires
        ``activity_deleted``.

        An app can delete only the files it uploaded. The user, with a token of their own, can
        delete any of their sources. For a source synced from a platform, the activities stay
        deleted unless the platform sends them again: when the athlete changes the activity
        there, or when the integration is reconnected.

        Args:
            source_id: The source's ID, for example an activity's ``source_id``.

        Raises:
            SweatStackNotFoundError: If the source does not exist, or the token may not delete
                it: the API answers both with 404. A retry after a lost response also gets
                404, for a delete that succeeded.
            SweatStackAPIError: If the API request fails for any other reason.

        Examples:
            ```python
            from sweatstack import Client

            client = Client()
            activity = client.activities.retrieve("act_123")
            source = client.sources.retrieve(activity.source_id)
            print(f"Deleting {source.filename}: activities {source.activity_ids}")
            client.sources.delete(source.id)
            ```
        """
        self._client._request("delete", f"/api/v1/sources/{source_id}")

    def delete_relayed(self, *, external_id: str) -> None:
        """Deletes a file your app relayed, by its own ID, and every activity made from it.

        Endpoint: ``DELETE /api/v1/sources``

        For an app that uploaded the file with ``activities.upload(..., external_id=...)``:
        for example, when the platform it came from deleted the activity, or the athlete asked
        you to. Each deleted activity fires ``activity_deleted``. Uploading a file with the
        same ``external_id`` afterwards creates a new source.

        Args:
            external_id: Your app's own ID for the file, as sent on upload.

        Raises:
            SweatStackNotFoundError: If your app relayed no file under this ID for the user. A
                retry after a lost response also gets 404, for a delete that succeeded.
            SweatStackAPIError: If the API request fails for any other reason.

        Examples:
            ```python
            from sweatstack import Client

            client = Client()
            client.sources.delete_relayed(external_id="1001")
            ```
        """
        self._client._request("delete", "/api/v1/sources", params={"external_id": external_id})
