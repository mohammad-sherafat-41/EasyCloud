# Managed passive Git scheduler

The scheduler is a one-shot command: python -m service_modules.scheduler.
It initializes the service metadata and invokes automation.poll_all_sources().
The supplied systemd timer runs every two minutes and does not require webhooks
or GitHub REST API polling.

Install the service and timer files from deploy/systemd on a single control
plane host. Create a dedicated easy-cloud system user and environment file at
/etc/easy-cloud/easy-cloud.env. Restrict the environment file to root and the
service account. The process needs outbound Git transport and write access to
the service SQLite database and local artifact directory.

    sudo systemctl daemon-reload
    sudo systemctl enable --now easy-cloud-git-poll.timer
    systemctl list-timers easy-cloud-git-poll.timer
    journalctl -u easy-cloud-git-poll.service -n 100

This is a single-host scheduler. For multiple control-plane replicas, add a
shared database lease/leader-election mechanism before enabling more than one
poller. Do not schedule this timer independently on every replica.
