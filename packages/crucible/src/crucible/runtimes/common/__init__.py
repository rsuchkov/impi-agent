# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What every runtime driver shares, and no driver owns.

A driver speaks one runtime's protocol: how a process is started, what it
says on the wire, how its events become the port's. Around that sits machinery
that is the same whichever runtime runs the agent — the pool of live sessions
and its bounds (:mod:`pool`), the limits a turn is held to (:mod:`limits`),
where a conversation's memory lives on disk (:mod:`memory`), what a process is
started with (:mod:`environment`), what it may touch (:mod:`scope`), the child
process itself with its stderr kept for the error that reports its death
(:mod:`process`), a per-agent home for a runtime's own files (:mod:`homes`),
what a folder a turn is given says to whoever works on it
(:mod:`project_instructions`), what of a profile's tools a conversation keeps
(:mod:`narrowing`) and the installed package a program comes from (:mod:`packages`).
It lives here so a second driver takes it as it is, and so the neutral layers
above (the cleanup of memory, the settings) depend on nothing of any one
runtime. Nothing in this package names a runtime.
"""
