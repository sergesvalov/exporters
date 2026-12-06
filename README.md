# exporters

Prometheus exporters.

Written with the help of [Claude Code](https://claude.com/claude-code).

| Exporter | What it exports |
|----------|-----------------|
| [cyprus-dams-exporter](cyprus-dams-exporter/) | Water levels of Cyprus reservoirs (dams) from the public fragmata.info API, refreshed twice a day. |
| [sagemcom-router-exporter](sagemcom-router-exporter/) | Sagemcom home router (GUI 2.0 JSON API): Wi-Fi clients and radios, internet and optical line, LAN ports, devices, neighboring networks. |
| [tplink-deco-exporter](tplink-deco-exporter/) | TP-Link Deco Wi-Fi mesh: nodes, satellite links, channels, which client is on which Deco and band. |

Addresses, logins and passwords are never stored in this repository: each exporter reads them
from local files that git ignores (`.env`, `router.env`, `deco.env`), created from the
`*.example` templates next to it.

## CI

The [Jenkinsfile](Jenkinsfile) tests and builds the exporters, and can push the images to your
registry and deploy them to your server with docker compose. Use one job for the whole repository,
which builds only the exporters that changed, or one job per exporter. See
[docs/jenkins.md](docs/jenkins.md).

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): free to use, change and share for any noncommercial
purpose (personal, hobby, research, education, nonprofit and public organizations). Selling it or
using it commercially needs a separate license from the author.
