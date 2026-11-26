# QQQ/SPY historical replay MCP

Run `assay.mcp.intraday_http:create_app` as a separate, single-worker service.
Install the API, MCP and intraday dependencies and a C++17 compiler. The
`assay-intraday.service` unit expects a release at `/opt/assay/intraday/current`.

Set `ASSAY_INTRADAY_MANIFEST`, `ASSAY_INTRADAY_PROTOCOL` and
`ASSAY_INTRADAY_STATE_DIR` in `/etc/assay/intraday.env`. Use absolute paths.
The manifest points to the `assay` user's read-only XNAS MBO and BBO-1s files.
The protocol freezes the dates, execution model, decision clock and data quality
thresholds. Use a fresh state directory for a changed protocol.

Copy the deployment's Assay authentication configuration into the environment
file. PortalQ deployments use the installed PortalQ adapter with an independent
`ASSAY_PORTALQ_SESSION_DIR` under `/var/lib/assay-intraday`. The MCP requires a
PortalQ API key with Assay read and run permission and intraday equity access.
Send the key as `Authorization: Bearer` or `X-API-Key`.

Route `/mcp/intraday/` to `127.0.0.1:19422` with the prefix `/mcp/intraday`
removed. Keep the original Host and let MCP responses stream without proxy
buffering. Cap request bodies for this route at 512 KB. The authenticated
workspace determines the persistent study path.
The request supplies factor expressions and research operations. One replay runs
at a time on the sidecar, and each workspace has its own holdout publication.
The HTTP schema publishes limits on expression size and rolling windows. New
development computation pauses above 4 GiB of retained results. Validation and
holdout have a 6 GiB admission threshold, and new computation requires 10 GiB of
filesystem space. Already published results remain available.
