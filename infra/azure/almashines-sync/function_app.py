"""Isolated opt-in AlmaShines timer."""

import os

import azure.functions as func

from sync_worker import run

DEFAULT_SCHEDULE = "0 0 13 * * *"
app = func.FunctionApp()


@app.function_name(name="AlmaShinesDirectorySync")
@app.timer_trigger(arg_name="timer", schedule=os.getenv("GMG_ALMASHINES_SYNC_SCHEDULE", DEFAULT_SCHEDULE),
                   use_monitor=True, run_on_startup=False)
def almashines_directory_sync(timer: func.TimerRequest):
    run()
