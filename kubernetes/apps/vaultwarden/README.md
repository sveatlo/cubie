# Vaultwarden

Vaultwarden is public at `https://vault.${DOMAIN_0}`. Members of the Authentik `app_vaultwarden` group can enroll and sign in. The master password unlocks the vault; it can't be used to sign in directly. Direct passkey sign-in is also disabled. Vaultwarden API keys remain enabled for automation and do not require Authentik.

## After merge

1. Point `vault.${DOMAIN_0}` at the same public ingress as the other public apps. From outside the LAN, confirm that Traefik serves a valid certificate for the new host.
2. Wait for Argo CD to create the `vaultwarden` namespace. Generate one random OIDC client secret and store it in an approved secret store. Apply it as `vaultwarden-oidc`, key `client-secret`, in **both** `authentik` and `vaultwarden`, using the [repository's SOPS workflow](../../../CLAUDE.md#add--rotate-a-secret). Don't commit plaintext. Vaultwarden won't start without its copy; the Authentik worker can start without its copy, but the Vaultwarden blueprint won't apply.
3. Restart the `authentik-worker` deployment so it reads the new Secret. In the Authentik admin UI, apply the `vaultwarden` blueprint and confirm it is successful. Rotate the two copies together; restart Vaultwarden and the worker and reapply the blueprint after rotation.
4. In Authentik, add only the approved users to `app_vaultwarden`. For each user, verify their current email and set the user attribute `vaultwarden_verified_email` to that exact address. If their address changes, review the new address before updating the attribute. Don't grant users permission to edit this attribute.

## Verify after deployment

- Confirm Vaultwarden starts and can write to `/data` as UID/GID `1000`. If it fails to create its keys or temporary files, check the NFS directory ownership and permissions; don't run Vaultwarden as root to fix it.
- From an external network, confirm `/alive` succeeds and `/admin` returns 404. Confirm the Authentik discovery document at `https://auth.${DOMAIN_0}/application/o/vaultwarden/.well-known/openid-configuration` reports the issuer with a trailing `/`.
- Sign in as an approved user in the web vault. Set a master password, then configure a Bitwarden client to use the self-hosted URL and sign in via SSO. If the client asks for an organization identifier, enter `vaultwarden`. Create a test item and check that it syncs between the client and the web vault. Add and download a disposable attachment to verify writes and reads on `/data`, then delete the test item.
- Try SSO in a separate session with a valid Authentik account outside `app_vaultwarden`; it must be denied. Try direct master-password sign-in for an enrolled account; it must also be denied.
- After the next `pg-dumps` run, confirm the job logs contain `ok   vaultwarden/vaultwarden-db` and the dated SQL dump exists under `vaultwarden/vaultwarden-db/` in the dump share.

## Storage and access removal

CloudNativePG stores the database on NFS. The nightly SQL dumps do **not** cover the retained `/data` volume, which holds attachments, Send files, and server keys. Retention keeps the volume on PVC deletion; it isn't a backup.

Removing a member from the Authentik group blocks new SSO authorizations. Don't rely on removal alone to revoke existing Vaultwarden sessions or API keys.

References: [Vaultwarden SSO](https://github.com/dani-garcia/vaultwarden/wiki/Enabling-SSO-support-using-OpenId-Connect) · [Authentik integration](https://integrations.goauthentik.io/security/vaultwarden/) · [Vaultwarden backup contents](https://github.com/dani-garcia/vaultwarden/wiki/Backing-up-your-vault)
