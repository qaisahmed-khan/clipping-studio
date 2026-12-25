"""Executable entry point; dispatch subprocess work before importing desktop widgets."""
import multiprocessing
import sys


def main():
    multiprocessing.freeze_support()
    if "--resolve-stream" in sys.argv:
        import json
        from dataclasses import asdict
        from pathlib import Path
        from clipper.core import Candidate,atomic_json
        from clipper.media import resolve_in_process
        index=sys.argv.index("--resolve-stream")
        request,result=map(Path,sys.argv[index+1:index+3])
        try:
            payload=json.loads(request.read_text("utf-8"))
            source=resolve_in_process(Candidate(**payload["candidate"]),payload["minimum"])
            atomic_json(result,{"source":asdict(source)})
        except Exception as exc:
            import traceback
            atomic_json(result,{"error":str(exc),"traceback":traceback.format_exc()})
        return
    if "--diagnose" in sys.argv:
        from clipper.desktop import diagnose
        diagnose()
        return
    from clipper.desktop import main as desktop_main
    desktop_main()


if __name__=="__main__":
    main()
