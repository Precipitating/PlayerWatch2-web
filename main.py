import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
os.chdir(BASE_DIR)

import server

if __name__ == "__main__":
    print(f"Working directory: {BASE_DIR}")
    server.serve()
