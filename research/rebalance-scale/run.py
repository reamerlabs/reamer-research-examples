"""Builds the C++ benchmarks against the kit and runs every case in Python and C++, each run in a
fresh process so peak memory is that run's own. Appends every run to results/<case>.json.

    KIT=/path/to/research-kit-4.21.3-linux_x86_64 python run.py [--repeat 3] [universe] [book] [names]

Python and C++ runs alternate, so a change in background load hits both. Needs a licence."""
import argparse, json, os, subprocess, sys
from pathlib import Path
import reamer_research as rr
from common import machine, save

ap = argparse.ArgumentParser()
ap.add_argument('cases', nargs='*', default=['universe', 'book'])
ap.add_argument('--repeat', type=int, default=3)
a = ap.parse_args()
kit = Path(os.environ['KIT'])
kit_version = subprocess.run([kit / 'bin' / 'reamer-csv-build', '--version'], capture_output=True,
                             text=True).stdout.split()[-1]
if kit_version != rr.__version__:
    sys.exit(f'the kit is {kit_version} but the Python package is {rr.__version__}: use one release')
SCRIPT = {'universe': 'universe', 'book': 'book', 'names': 'book'}   # names: book.py on 32,768
compiler = subprocess.run(['c++', '--version'], capture_output=True, text=True).stdout.splitlines()[0]

for case in a.cases:
    if not (Path('data') / f'{case}.bars').exists():
        subprocess.run([sys.executable, 'gen_bars.py', case], check=True)
    prog = SCRIPT[case]
    subprocess.run(['c++', '-std=c++20', '-O2', f'{prog}.cpp', f'-I{kit}/include', f'-L{kit}/lib',
                    '-lreamer_research', f'-Wl,-rpath,{kit}/lib', '-o', prog], check=True)
    for i in range(a.repeat):
        subprocess.run([sys.executable, f'{prog}.py', case], check=True)
        m = machine()
        out = subprocess.run([f'./{prog}', case], check=True, capture_output=True, text=True).stdout
        save(case, 'c++', dict(release=kit_version, **json.loads(out.strip().splitlines()[-1]),
                               machine=dict(m, compiler=compiler)))
