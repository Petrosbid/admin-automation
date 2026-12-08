import asyncio
from contextlib import asynccontextmanager, suppress


async def _kill_and_reap(proc):
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            proc.kill()
    # Drain redirected pipes too. A full, paused pipe can block wait().
    await proc.communicate()


@asynccontextmanager
async def managed_process(*cmd, **kwargs):
    """Keep the child owned until it exits, including cancellation during spawn."""
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(*cmd, **kwargs))
    try:
        proc = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        # The OS may already have launched the child before we get its handle.
        try:
            proc = await spawn
        except Exception:
            pass  # Spawn failed. Preserve the cancellation for the caller.
        else:
            await _kill_and_reap(proc)
        raise

    try:
        yield proc
    finally:
        if proc.returncode is None:
            await _kill_and_reap(proc)
