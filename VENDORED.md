# Vendored audit engines

The files in `tools/` are byte-identical copies of the single-file CLIs
from their home repositories. They are never edited here. To update one,
copy the new version of the module from its home repo over the file in
`tools/` and run the test suite.

| Vendored file | Source repo | Repo head when vendored |
| --- | --- | --- |
| `tools/carrier_safety_doctor.py` | https://github.com/aamirtechs/carrier-safety-doctor | `1dab394e070b496804404575cc8a0a950146dd42` |
| `tools/support_queue_doctor.py` | https://github.com/aamirtechs/support-queue-doctor | `a6cdc76523e2ac8d26a56f7dbd03bfa629e5893b` |
| `tools/zendesk_sla_doctor.py` | https://github.com/aamirtechs/zendesk-sla-doctor | `d514e8da218134d98be08e6d01897a604c8d395f` |
| `tools/zendesk_organization_doctor.py` | https://github.com/aamirtechs/zendesk-organization-doctor | `60ee7ec14bbb8ac12282d4d047bad7acce0f0cc1` |
| `tools/truck_hos_doctor.py` | https://github.com/aamirtechs/truck-hos-doctor | `15a2f9473d012930b7e43975a2a563146dc73406` |
| `tools/woo_attribute_doctor.py` | https://github.com/aamirtechs/woo-attribute-doctor | `2cd9b10c135ba462b5f04293a7def6d197a273b9` |
| `tools/woo_review_doctor.py` | https://github.com/aamirtechs/woo-review-doctor | `a1951213db2bca35a66d55c543de4f4f141b4064` |
| `tools/wp_role_doctor.py` | https://github.com/aamirtechs/wp-role-doctor | `80a0a34061d4f0ecf90f791fa95f94c2066289e3` |

Vendored on 2026-12-08. The head commits above are the source repos'
`main` heads at vendoring time, recorded with `git ls-remote`. A source
repo may have moved since; the copy in `tools/` is the version this
server runs until it is refreshed.
