"""Beta 8 of hass-anycubic-next (D37, D39): every ACE unit from the printer
list, and the elapsed time the printer last reported in a job's settings.

The shapes are hass-anycubic #51's (a Kobra 4 with two ACE 2 Pro, mid-print
from the second unit), with the ids 0 and 1 the report asks tests to use.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from anycubic_cloud_client import CloudSecrets, Job, PrinterDetail, PrinterSummary

from .conftest import FakeSession, envelope, make_client
from .payloads import JOB_RECORD, PRINTER_DETAIL, PRINTER_ID

SECOND_UNIT_COLOURS = ([255, 115, 56], [33, 39, 33], [253, 219, 39], [61, 178, 78])


def unit(box_id: int, loaded_slot: int, colours: Any) -> dict[str, Any]:
    return {
        "id": box_id,
        "status": 1,
        "temp": 26,
        "humidity": 31,
        "model_id": 40002,
        "auto_feed": 1,
        "loaded_slot": loaded_slot,
        "feed_status": {"code": 200, "type": -1, "current_status": -1},
        "drying_status": {"status": 0, "duration": 0, "target_temp": 0},
        "slots": [
            {
                "index": index,
                "type": "PLA High Speed",
                "color": colour,
                "status": 4,
                "edit_status": 1,
            }
            for index, colour in enumerate(colours)
        ],
    }


FIRST_UNIT_COLOURS = ([241, 240, 237], [225, 6, 0], [62, 85, 171], [61, 178, 78])


def two_unit_detail() -> dict[str, Any]:
    """E6 of the two-unit printer: the first unit alone, two version entries."""
    data = copy.deepcopy(PRINTER_DETAIL)
    data["multi_color_box"] = unit(0, -1, FIRST_UNIT_COLOURS)
    version = data["multi_color_box_version"][0]
    data["multi_color_box_version"] = [
        {**version, "box_id": 0, "box_name": "ACE 2 Pro"},
        {**version, "box_id": 1, "box_name": "ACE 2 Pro"},
    ]
    data["max_box_num"] = 2
    return data


def printer_row() -> dict[str, Any]:
    """The same printer's E4 row: every unit, each with its own loaded slot."""
    return {
        "id": PRINTER_ID,
        "name": "Kobra 4",
        "device_status": 1,
        "is_printing": 2,
        "max_box_num": 2,
        "multi_color_box": [
            unit(0, -1, FIRST_UNIT_COLOURS),
            unit(1, 1, SECOND_UNIT_COLOURS),
        ],
    }


# -- D37: E6 names the first unit; E4 names them all ---------------------------------


def test_d37_printer_record_names_the_first_unit_and_gives_the_second_away() -> None:
    detail = PrinterDetail.from_data(two_unit_detail())
    assert [u.id for u in detail.ace_units] == [0]
    assert detail.max_box_num == 2
    assert detail.has_several_ace_units


def test_d37_one_version_entry_gives_nothing_away() -> None:
    assert not PrinterDetail.from_data(PRINTER_DETAIL).has_several_ace_units
    assert not PrinterDetail.from_data({"id": 1}).has_several_ace_units


def test_d37_printer_list_row_names_every_unit() -> None:
    row = PrinterSummary.from_data(printer_row())
    assert [u.id for u in row.ace_units] == [0, 1]
    first, second = row.ace_units
    assert first.loaded_slot_raw == -1
    assert second.loaded_slot_raw == 1
    assert second.loaded_slot == 1
    assert second.model_id == 40002
    assert second.humidity == 31
    assert [s.color for s in second.slots] == [tuple(c) for c in SECOND_UNIT_COLOURS]
    assert {s.material for s in second.slots} == {"PLA High Speed"}
    assert row.max_box_num == 2


def test_d37_printer_list_row_without_units() -> None:
    row = PrinterSummary.from_data({"id": 1})
    assert row.ace_units == ()
    assert row.max_box_num is None
    # A lone object still reads as one unit; junk entries are skipped.
    lone = PrinterSummary.from_data({"id": 1, "multi_color_box": unit(0, 2, ())})
    assert [u.id for u in lone.ace_units] == [0]
    junk = PrinterSummary.from_data({"id": 1, "multi_color_box": [None, {"x": 1}]})
    assert junk.ace_units == ()


async def test_d37_get_printers_reads_the_units(
    http: FakeSession, secrets: CloudSecrets
) -> None:
    http.add("GET", "/work/printer/getPrinters", envelope([printer_row()]))
    (row,) = await make_client(http, secrets).get_printers()
    assert row.id == PRINTER_ID
    assert [u.id for u in row.ace_units] == [0, 1]
    assert len(http.calls_to("/work/printer/getPrinters")) == 1


# -- D39: the printer's elapsed time in the job's settings ---------------------------


def test_d39_settings_print_time() -> None:
    record = copy.deepcopy(JOB_RECORD)
    record["print_time"] = 3358
    record["settings"] = json.dumps({"curr_layer": 3, "print_time": 5})
    job = Job.from_data(record)
    assert job.print_time == 3358
    assert job.settings is not None
    assert job.settings.print_time == 5
    record["settings"] = {"print_time": "369"}
    job = Job.from_data(record)
    assert job.settings is not None
    assert job.settings.print_time == 369


def test_d39_settings_without_print_time() -> None:
    record = copy.deepcopy(JOB_RECORD)
    record["settings"] = {"curr_layer": 3}
    job = Job.from_data(record)
    assert job.settings is not None
    assert job.settings.print_time is None
    record["settings"] = {"print_time": "soon"}
    job = Job.from_data(record)
    assert job.settings is not None
    assert job.settings.print_time is None
