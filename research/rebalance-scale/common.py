"""Timing and the machine record shared by universe.py and book.py."""
import json, os, platform, resource, subprocess, sys
from pathlib import Path


def peak_rss_mb():
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)


def machine():
    cpu = next((l.split(':', 1)[1].strip() for l in open('/proc/cpuinfo') if l.startswith('model name')), '')
    mem = next(int(l.split()[1]) for l in open('/proc/meminfo') if l.startswith('MemTotal'))
    return dict(cpu=cpu, logical_cpus=os.cpu_count(), ram_gb=round(mem / 2**20, 1),
                os=platform.platform(), python=platform.python_version(),
                load_avg_1m_at_start=os.getloadavg()[0])


def save(case, lang, row):
    """Appends one run to results/<case>.json."""
    path = Path('results') / f'{case}.json'
    path.parent.mkdir(exist_ok=True)
    runs = json.loads(path.read_text()) if path.exists() else []
    runs.append(dict(case=case, language=lang, **row))
    path.write_text(json.dumps(runs, indent=1) + '\n')
    print(json.dumps(runs[-1]))


def summary_counts(s):
    keys = ('total_orders', 'filled_orders', 'cancelled_orders', 'rejected_orders', 'trades')
    return {k: int(s[k]) for k in keys}
