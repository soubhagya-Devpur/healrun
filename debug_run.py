import faulthandler
import sys

faulthandler.dump_traceback_later(300, exit=True)

from healrun.cli import main

sys.exit(main(sys.argv[1:]))