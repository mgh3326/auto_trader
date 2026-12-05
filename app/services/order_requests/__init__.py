"""hk 8471 — order requests from level plans: preview, then create.

A live account gets one board-channel order proposal (pending operator
approval, no broker call); a mock account gets one send through its existing
mock path with ``level_plan.<rule_version>`` attribution. Importing this
package loads no broker or order surface.
"""
