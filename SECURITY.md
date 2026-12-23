# Reporting a security issue

Do not post raw run directories, model transcripts, credentials, private source code or customer data in a public issue. Use GitHub's private vulnerability reporting feature if it is enabled for this repository. Otherwise ask the maintainer for a private contact channel without disclosing the issue.

## Trust model

Run only workflows, programs and agent backends you trust. PulseLoop launches processes with local privileges and may modify files or publish changes to a local Git branch. A Git worktree separates changes but does not isolate the operating system. Review the declared scope, commands and credentials before execution. Use an isolated environment and limited credentials for experiments.

Treat logs and generated artifacts as private. Redaction is best effort and does not cover every filename, environment value or model response. Review changes and test results before approval. No release support guarantees are offered during alpha.
