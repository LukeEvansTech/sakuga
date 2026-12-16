# Deploying

The cluster manifests live in the cluster repository, under `kubernetes/apps/custom/sakuga/`,
where they are validated; none is kept here.

## Releasing a new version

`deploy/release.sh <version>` does the release: it tags `main`, waits for the image build, reads
the image's digest, and opens a pull request in the cluster repository that pins it. Without
`--yes` it only says what it would do. It stops at the pull request: merging it, and checking
the rollout afterwards, stay with a person.

Do not release around 07:00 or 19:00: a sweep starts then and can take over half an hour, and a
restart cuts it off. One cut off runs again at start-up.
