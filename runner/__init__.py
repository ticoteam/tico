"""The one legacy `runner` entry point left, forwarded to runner_support/.

`python -m runner.cloud_machine boot` (runner/cloud_machine.py): cloud machine images saved before the boot unit said
`python -m runner_support.cloud_machine boot` (v0.6.315). Such an image's first boot moves its checkout to the hub's
release before it enrolls, on the image's old code, and boots again through this module when enrolling fails; a boot
that gets here moves the unit to runner_support (cloud_machine.py move_boot_unit). Nothing counts saved images, so this
stays until a person decides they are gone.

`python -m runner ...` (runner/__main__.py, for launchd plists and systemd units older installs wrote) is deleted: every
in-service computer started through runner_support, and the server holds a Mac or Linux computer that does not on its
release (backend/runner_versions.py held).

Every other module of runner_support/ is imported by its own name. The other `runner.<module>` forwarders were removed
because no supported release predates the move to runner_support/ (first shipped in v0.5.94).
"""
