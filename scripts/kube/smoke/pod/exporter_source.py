# argv[1] is the source; raises when the exporter cannot read it
import sys

from orchestration import exporter

getattr(exporter, f"collect_{sys.argv[1]}")()
