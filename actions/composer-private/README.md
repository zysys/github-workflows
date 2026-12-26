# `actions/composer-private`

Composite action: `composer install --no-dev` for a consumer that depends on
private `zysys` packages (e.g. `zysys/ui-kit`), with no per-repo deploy keys
and no vendored copies.

It mints a short-lived GitHub App installation token (Contents: read, limited
to the repos you list) and hands it to Composer through `COMPOSER_AUTH` for that
one step. Nothing is written to disk, so nothing leaks into the deploy tree.
If the credentials are missing it fails with exit 4 before Composer runs.

## Use it

```yaml
- uses: zysys/github-workflows/actions/composer-private@<full-commit-sha>
  with:
    app-id: ${{ vars.ZYSYS_PACKAGES_APP_ID }}
    private-key: ${{ secrets.ZYSYS_PACKAGES_APP_KEY }}
    repositories: ui-kit
    composer-file: composer.deploy.json
```

The manifest must reference each package over HTTPS, not SSH:

```json
{ "type": "vcs", "url": "https://github.com/zysys/ui-kit.git", "no-api": true }
```

## Add a consumer repo

1. Set the variable `ZYSYS_PACKAGES_APP_ID` and the secret `ZYSYS_PACKAGES_APP_KEY`
   on the consumer repo (free-plan org secrets do not reach private repos, so
   this is per repo).
2. Call the action as above. Pin it by full commit SHA.

## Add a package

Add the package repo to the App's installation on the `zysys` org (Contents:
read only), then list its name in `repositories`. No consumer secret changes.

## Inputs

| Input               | Default                                                         | Meaning                                |
| ------------------- | --------------------------------------------------------------- | -------------------------------------- |
| `app-id`            | required                                                        | App ID                                 |
| `private-key`       | required                                                        | App private key                        |
| `repositories`      | required                                                        | Package repo names (no owner) to grant |
| `owner`             | `zysys`                                                         | Org with the App installed             |
| `working-directory` | `.`                                                             | Directory with the manifest            |
| `composer-file`     | `composer.json`                                                 | Manifest name (`COMPOSER`)             |
| `composer-args`     | `--no-dev --no-interaction --no-progress --optimize-autoloader` | Args to `composer install`             |
