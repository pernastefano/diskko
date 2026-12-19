"""Clean up after a download the user stopped to choose another candidate.

The request already went back to the choice of a folder (that is a database change, made on the
page). What is left is outside the database: the transfers in SLSKD, which are taken out, and the
files already received, which are set aside in the quarantine (never deleted: the quarantine page
can give them back).
"""

import asyncio
from pathlib import Path

from app.integrations.slskd_client import SlskdClient, SlskdError, SlskdNotConfigured
from app.jobs.context import JobContext
from app.jobs.errors import PermanentJobError
from app.jobs.registry import job_handler
from app.services.importer import library_import as lib


@job_handler("stop_download", queue="slskd", max_attempts=2, backoff_base=30)
async def stop_download(ctx: JobContext) -> None:
    request_id = int(ctx.payload["request_id"])
    transfers = ctx.payload.get("transfers") or []
    try:
        client = SlskdClient(ctx.settings)
    except SlskdNotConfigured as exc:
        raise PermanentJobError(str(exc)) from exc
    removed = 0
    async with client:
        for username, transfer_id in transfers:
            try:
                await client.cancel_transfer(str(username), str(transfer_id), remove=True)
                removed += 1
            except SlskdError as exc:
                await ctx.log(f"Could not remove a transfer: {exc}", "warning")
    await ctx.log(f"{removed} of {len(transfers)} transfer(s) removed from SLSKD")
    await ctx.progress(60, "Transfers removed")

    try:
        source = lib.request_dir(ctx.settings, ctx.payload.get("dest_dir"), request_id)
    except Exception as exc:  # noqa: BLE001 - the folder may be out of reach, not a failure
        await ctx.log(f"The downloads folder was not touched: {exc}")
        return
    if not source.is_dir() or not any(Path(source).rglob("*")):
        await ctx.log("Nothing was received yet: no files to set aside")
        return
    moved = await asyncio.to_thread(
        lib.quarantine,
        source,
        lib.quarantine_root(ctx.settings),
        request_id,
        "download stopped to choose another candidate",
    )
    await ctx.log(f"The files received so far were set aside in {moved}")
    await ctx.progress(100, "Done")
