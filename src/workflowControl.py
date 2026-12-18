"""Share an instrument reservation across GUI commands and background workflows."""
from functools import wraps
import threading
from tkinter import messagebox


def manual_command(command):
    @wraps(command)
    def guarded(tab, *args, **kwargs):
        if getattr(getattr(tab, "main_gui", None), "covariance_mapping_active", False):
            return
        lock = tab.instruments.workflow_lock
        if not lock.acquire(blocking=False):
            messagebox.showinfo("Instruments in use", "Wait for the current workflow to finish.",
                                parent=tab.parent)
            return
        try:
            return command(tab, *args, **kwargs)
        finally:
            lock.release()
    return guarded


def start_reserved_worker(lock, target, args=(), *, daemon=None):
    """Reserve before dispatch. Release on completion, error, or failed dispatch."""
    if not lock.acquire(blocking=False):
        return None

    def run():
        try:
            target(*args)
        finally:
            lock.release()

    try:
        worker = threading.Thread(target=run, daemon=daemon)
        worker.start()
        return worker
    except BaseException:
        lock.release()
        raise
