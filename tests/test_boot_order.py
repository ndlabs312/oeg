"""Boot ordering contract: firstboot -> netd -> deploy -> runtime-apply -> configd.

The API must not be able to apply a change before the first boot baseline
exists. Ordering covers a normal boot; the last two tests cover the case where
the API is up and there is no baseline anyway (live setup, failed firstboot).
"""
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from oeg import firstboot, runtime_worker
from oeg.store import Store, StoreError

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "image/overlay/etc/systemd/system"
CHAIN = ["oeg-firstboot.service", "oeg-netd.service", "oeg-deploy.service",
         "oeg-runtime-apply.service", "oeg-configd.service"]


def directives(unit: str, key: str) -> set[str]:
    values = set()
    for line in (UNITS / unit).read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep and name == key:
            values.update(value.split())
    return values


def predecessors() -> dict[str, set[str]]:
    """unit -> units ordered directly before it, among our own services."""
    names = {path.name for path in UNITS.glob("oeg-*.service")}
    before = {name: directives(name, "After") & names for name in names}
    for name in names:
        for later in directives(name, "Before") & names:
            before[later].add(name)
    return before


def ancestors(graph, unit, path=()):
    if unit in path:
        raise AssertionError("ordering cycle: " + " -> ".join(path + (unit,)))
    found = set()
    for parent in graph[unit]:
        found |= {parent} | ancestors(graph, parent, path + (unit,))
    return found


class BootOrderTests(unittest.TestCase):
    def test_no_ordering_cycle(self):
        graph = predecessors()
        for unit in graph:
            ancestors(graph, unit)

    def test_chain_is_ordered(self):
        graph = predecessors()
        for index, unit in enumerate(CHAIN):
            missing = set(CHAIN[:index]) - ancestors(graph, unit)
            self.assertEqual(missing, set(), f"{unit} can start before {missing}")

    def test_starting_the_api_pulls_in_the_chain(self):
        # After= only orders units that are in the same transaction.
        pulled, pending = set(), ["oeg-configd.service"]
        while pending:
            for wanted in directives(pending.pop(), "Wants"):
                if wanted not in pulled and (UNITS / wanted).is_file():
                    pulled.add(wanted)
                    pending.append(wanted)
        self.assertLessEqual(set(CHAIN[:-1]), pulled)

    def test_every_chain_unit_is_enabled_by_every_delivery_path(self):
        for name in ("image/build-image.sh", "image/build-iso.sh",
                     "packaging/debian/oeg.postinst"):
            text = (ROOT / name).read_text()
            for unit in CHAIN:
                self.assertIn(unit, text, name)

    def test_worker_refuses_apply_without_a_baseline(self):
        with mock.patch.object(runtime_worker, "runtime_lock", lambda **_: nullcontext()), \
                mock.patch.object(runtime_worker, "_open_state", return_value=(-1, -1)), \
                mock.patch.object(runtime_worker.os, "close"), \
                mock.patch.object(runtime_worker, "_current_revision", return_value=1), \
                mock.patch.object(runtime_worker, "_apply_one") as apply_one:
            result = runtime_worker.apply_request(Path("state"), Path("run"), 1, None)
        self.assertFalse(result["ok"])
        self.assertIn("no prior runtime revision", result["error"])
        apply_one.assert_not_called()

    def test_rejected_early_commit_does_not_block_firstboot(self):
        seed = (ROOT / "image/overlay/etc/oeg/seed.json").read_text()

        def refuse(*_):
            raise RuntimeError("no prior runtime revision exists")

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            api_store = Store(state, runtime_apply=refuse)
            with self.assertRaises(StoreError):
                api_store.commit_document({"system": {"hostname": "early"}}, "too early")
            self.assertIsNone(api_store.current())
            (state / "seed.json").write_text(seed)
            firstboot.main(["--seed", str(state / "seed.json"), "--state", str(state)])
            self.assertIsNotNone(Store(state).current())
            self.assertTrue((state / "firstboot-complete").is_file())


if __name__ == "__main__":
    unittest.main()
