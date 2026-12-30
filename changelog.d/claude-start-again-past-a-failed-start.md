### Added — a computer whose first start failed can be set up again, on Linux

"Start again" (`start-again-status` and `start-again` in `host-install-v1.sh`) also takes a computer whose own first start was under way and then failed or stopped. It stops that start's services, removes them and setup's folder, so that a newer version can set the computer up anew. The approvals and the saved Claude sign-in go with it. A start that finished well, a team, somebody's own files or services, or a computer in use are refused, and nothing is removed then. On a Mac such a start is still refused.
