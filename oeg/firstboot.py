"""Apply a local seed exactly once. Supply /etc/oeg/seed.json before boot."""
import argparse
from pathlib import Path
from . import bootstrap
from .store import Store


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', type=Path, default=Path('/etc/oeg/seed.json'))
    parser.add_argument('--state', type=Path, default=Path('/var/lib/oeg'))
    parser.add_argument('--print-plan', action='store_true')
    args = parser.parse_args(argv)
    plan = bootstrap.plan(args.seed.read_text())
    if args.print_plan:
        print(plan)
        return
    store = Store(args.state)
    marker = args.state / 'firstboot-complete'
    if marker.exists():
        return
    if store.current() is not None:
        raise RuntimeError('existing configuration without firstboot marker; refusing to bootstrap again')
    bootstrap.apply(plan, store)
    marker.write_text('complete\n')

if __name__ == '__main__': main()
