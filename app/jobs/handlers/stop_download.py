"""Clean up after a download that was stopped, changed or cancelled.

The request already went back to the choice of a folder (or was cancelled): that is a database
change, made on the page. What is left is outside the database: the transfers in SLSKD, which are
taken out, and the files already received, which are DELETED so that they never mix with the files
of the next download for the same request.
"""

import asyncio

from app.integrations.slskd_client import SlskdClient, SlskdError, SlskdNotConfigured
from app.jobs.context import JobContext
from app.jobs.registry import job_handler
from app.services.importer import library_import as lib


@job_handler("stop_download", queue="slskd", max_attempts=2, backoff_base=30)
async def stop_download(ctx: JobContext) -> None:
    request_id = int(ctx.payload["request_id"])
    transfers = ctx.payload.get("transfers") or []
    removed = 0
    if transfers:
        try:
            client = SlskdClient(ctx.settings)
        except SlskdNotConfigured as exc:
            await ctx.log(
                f"SLSKD is not configured: the transfers were left alone ({exc})", "warning"
            )
        else:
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
        deleted = await asyncio.to_thread(
            lib.delete_request_files, ctx.settings, ctx.payload.get("dest_dir"), request_id
        )
    except OSError as exc:
        await ctx.log(f"The downloaded files could not be deleted: {exc}", "warning")
        return
    await ctx.log(f"{deleted} downloaded file(s) deleted")
    await ctx.progress(100, "Done")
