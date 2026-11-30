"""
recipes.catalog.destructive_stress_test — full write/read workout for a
second-hand or repurposed drive before it joins an array.

Short self-test → badblocks -w over the whole drive → Long self-test, so the
Long test reads back a surface that has just been written end to end.
ERASES THE DRIVE.
"""

from dataclasses import replace

from drives.drive_models import DriveContext
from operations.catalog.badblocks_write_test import BadblocksWriteTestOperation, smallest_block_size
from operations.operation import ParamSpec
from recipes.checks import FAIL_ON_NEW_REMAPS, REMAP_SIGNALS, NoIncrease
from recipes.recipe import Recipe, Step

# The badblocks step's own options, offered as the recipe's (block size is
# worked out per drive instead).
_BADBLOCKS_PARAMS = {spec.name: spec for spec in BadblocksWriteTestOperation.params}


def _badblocks_param(name: str, label: str) -> ParamSpec:
    return replace(_BADBLOCKS_PARAMS[name], label=label)


class DestructiveStressTestRecipe(Recipe):
    name = "Destructive Stress Test"
    description = ("Short self-test, a badblocks write test over the whole drive, then a Long self-test. "
                   "For second-hand or repurposed drives before they hold data. Erases the drive.")
    destructive = True
    params = [
        _badblocks_param("patterns", "badblocks patterns"),
        _badblocks_param("passes", "badblocks clean passes"),
        _badblocks_param("max_bad_blocks", "Stop badblocks after bad blocks"),
        FAIL_ON_NEW_REMAPS,
    ]

    def plan(self, context: DriveContext, params: dict) -> list[Step]:
        check = NoIncrease(REMAP_SIGNALS) if params["fail_on_new_remaps"] else None
        badblocks = {"block_size": smallest_block_size(context), "patterns": params["patterns"],
                     "passes": params["passes"], "max_bad_blocks": params["max_bad_blocks"]}
        return [
            Step("smart_self_test_short", check=check),
            Step("badblocks_write_test", badblocks, check=check),
            Step("smart_self_test_long", check=check),
        ]
