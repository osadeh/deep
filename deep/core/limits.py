"""Every number the upgrade relies on. Always read as limits.NAME, so that tests can shorten them.

Sizes are in bytes, times in seconds.
"""

MB = 1 << 20

# Space
RESERVE = 64 * MB
UPGRADE_ROOM = 512 * MB  # more than MARGIN, and only if the image must be downloaded
MARGIN = 512 * MB  # other programs keep writing during the upgrade
START_ROOM = 16 * MB  # what Docker needs to start a container, many times over
HELD_BACK = 16 * MB  # ext4 calls up to this much free, although not even root may use it
RELEASE_BELOW = 64 * MB
REFILL_ABOVE = 1024 * MB
REFILL_AFTER = 60.0
WATCH_EVERY = 2.0

# Steps
TRIES_PREPARING = 3
TRIES_SWITCHING = 5
TRIES_RESTORING = 5
RETRY_AFTER = 2.0
# After each try in `restoring`. No agent serves meanwhile, so the first ones come soon; all together they outlast a
# Docker that is still busy with starting everything after a boot.
RESTORE_AFTER = (2.0, 5.0, 15.0, 30.0)
ATTENTION_EVERY = 300.0  # then `restoring` is tried again
BUSY_TRIES = 5  # while a name is busy, within one try
BUSY_AFTER = 2.0
ANSWER_WITHIN = 5.0
PAUSE_CHECK_EVERY = 1.0
PAUSE_LONGEST = 120.0  # then exit, so that the restart mounts a fresh Docker socket
EXIT_FOR_RESTART = 75
UNEXPECTED_AFTER = 5.0  # before the main loop starts over

# Waiting for others
PROBE_WITHIN = 60.0
READY_WITHIN = 60.0  # the updater, before the hand-over
PROVE_WITHIN = 120.0
PROVE_STEADY = 10.0
REVIVE_EVERY = 5.0
LOOK_EVERY = 1.0  # in the idle loops, and while waiting for a file or a lock of another container
REQUEST_WITHIN = 10.0  # for the lock, when an upgrade is requested
STOP_WITHIN = 10  # then Docker kills the container

OPERATIONS_KEPT = 20
LOG_LINES = 1000  # of a failed agent's log, and not more than LOG_SIZE: the disk may be nearly full
LOG_SIZE = MB
REASON_LINES = 20  # of a failed probe's log, for the journal
