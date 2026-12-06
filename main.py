import sys
from core.tasks import runTasks

if __name__ == "__main__":
    ok = runTasks()
    sys.exit(0 if ok else 1)
