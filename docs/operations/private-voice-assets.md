# Private voice asset custody

Private recordings are not production corpus members merely because they exist
under the checkout. A mapping is not allowed to silently substitute another
identity when its requested recording is excluded or unavailable.

## Current dispositions

| Identity | Exact asset | Custody and serving decision |
| --- | --- | --- |
| Hyacinth | `voices/hyacinth-ref.wav`, SHA-256 `94d5e48cd393650fd0ee67186ff88439e620b0b83f4dad3fe17918b04e8cb7e4` | Accepted production reference, kept unchanged by the final corpus adjudication. The older trim proposal is superseded. |
| Vixen historical original | `voices/vixen-ref-original.wav`, SHA-256 `91b6c3ca44d037aa3ec50fc18c920961096b1118564d477b1a99e13ab58b13ba` | Tracked historical evidence from the later trim lineage. No production profile refers to it; retaining it does not make it a serving identity. |
| Vixen orphan | `scratch_v/private-reference-archive/vixen-ref.wav`, SHA-256 `d9962b4ca825b9aa386c787e520e2ddaff97f373a710529964ef48b84433b43c` | Preserved private exclusion evidence. It has no indexed production profile and is neither deleted nor silently admitted. |
| Vixen expressive route | Profile `vixen-seydoux-drama-reviewed`; Seydoux reference SHA-256 `a8bd5856cb6dfc1bc06dd0a49d9d146503fa9e7de25d308e0cae2cdacb438d44` | Separate, positively reviewed private expressive choice for the M5 Vixen profile. It does not convert the orphan above into a production asset. |
| Elon Musk | `voices/elon-musk-ref.wav`, SHA-256 `784ebfe0bd532b3c6ee5fad3a9e4f6a2a3f60a807be5c3246ba495a0e244eca4` | Private opt-in expressive reference. The same bytes are held under `var/expressive-voice/voices/`; `fish-elon-musk` has an exact transcript and extraction record. The Qwen gallery profile remains deactivated. No public release grant or human listening approval is claimed. |

The tracked project mapping names `natalie-ws25` and `vixen` explicitly as
`voice: none`. This preserves those identities as deliberate silence on the
production resolver instead of falling through to an unrelated default voice.
The M5 Vixen profile's explicit command-provider configuration remains its
authoritative expressive route.

## When a human decision is actually required

Engineering can preserve, hash, index, exclude, and route these assets without
inventing an acoustic verdict. Human listening is required before changing one
of these bounded claims:

- promoting the private Elon reference to the production gallery;
- replacing the reviewed Vixen expressive choice;
- claiming that a generated performance sounds like its intended person; or
- granting a private recording a public-release identity.

No such promotion or replacement is required for current production or
expressive availability. Until one is requested, the assets stay in the custody
lanes above and do not create an open engineering programme.
