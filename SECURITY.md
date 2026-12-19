# Security Policy

We take the security of **`myshippedpy`** and its associated services seriously. This document outlines supported versions, baseline security practices, and how to report vulnerabilities responsibly.

---

## Supported Versions

| Branch / Version | Supported |
| :--- | :---: |
| `master` (latest) | ✅ Yes |
| Older commits / tags | ❌ No |

---

## Security Baseline & Guardrails

- **Zero Hardcoded Secrets:** API keys, tokens, service account keys, and credentials must never be committed to Git. Secrets are managed via environment variables or Google Cloud Secret Manager.
- **Least-Privilege Access:** IAM roles, OAuth scopes, and workload identities follow least-privilege and keyless authentication (Workload Identity Federation where applicable).
- **Container & Supply-Chain Hygiene:** Container images use multi-stage builds, run as non-root users, and undergo routine dependency updates.

---

## Reporting a Vulnerability

If you discover a security vulnerability in this repository:

1. **Do NOT open a public GitHub issue.**
2. Report it privately using GitHub Private Vulnerability Reporting:  
   👉 **https://github.com/jpaquay/myshippedpy/security/advisories/new**
3. Alternatively, reach out directly to **Jerome CG Paquay (`@jpaquay`)** via the contact channels on [web3.netdev.be](https://web3.netdev.be/).
4. Please include:
   - Description of the vulnerability and potential impact.
   - Reproduction steps or minimal Proof-of-Concept (PoC).
   - Suggested remediation, if known.

---

## Response & Disclosure Policy

- **Acknowledgement:** We aim to acknowledge vulnerability reports within **48 hours**.
- **Remediation:** Confirmed vulnerabilities are prioritized and patched on `master` as quickly as possible.
- **Disclosure:** Please allow reasonable time for remediation before any public disclosure.
