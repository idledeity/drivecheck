import type { Drive } from "./types"

/** Why the bay LED controls are disabled: the udev rule isn't installed. */
export const BAY_LED_SETUP_HINT = "DriveCheck isn't allowed to set bay LEDs yet: run scripts/install-bay-leds.sh once"

/** Whether the card shows its Locate light: blinking, a recent stop, or a bay LED on. */
export function showsLocateLight(drive: Drive): boolean {
  return drive.locate !== null || !!drive.bay_leds?.locate || !!drive.bay_leds?.fault
}
