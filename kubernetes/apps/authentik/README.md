# Mailcow LDAPS

The Mailcow Pi connects to `ldap-mailcow.${DOMAIN_0}:636` via a private DNS override. Authentik's LDAP base DN is `dc=mailcow,dc=internal`. The TCP proxy does not forward new connections at startup until its health check verifies the Authentik certificate. Leave hostname and certificate verification enabled in Mailcow.

## Before enabling mailbox login

1. Confirm the `mailcow-ldaps` Certificate is ready, Authentik has imported it, and the `mailcow-ldap` blueprint has applied successfully. If the blueprint ran before the certificate was imported, reapply it after the key pair appears.
2. From the Pi, verify an LDAPS handshake with the expected hostname and trusted chain. From another LAN client and an ordinary pod, verify the VIP and direct pod listeners do not accept LDAP traffic. Do not configure Mailcow LDAP or grant access until these checks pass.
3. Keep Mailcow admin and `postmaster` on local authentication. After the first certificate renewal, check that the outpost serves the renewed certificate.

## Rollback

1. If any Mailcow mailbox uses LDAP, switch it back to its local authentication source and test login before removing the endpoint. Disable Mailcow's LDAP configuration and remove the private DNS override if they were added for this integration.
2. Revert the integration in Git and confirm Argo CD prunes the `mailcow-ldaps` Service and stops mounting the `mailcow-ldap` blueprint. Confirm Authentik no longer has a blueprint instance that can reapply it. Removing the blueprint does not undo the objects it created.
3. In Authentik, delete only the `mailcow-ldap` outpost. Verify the generated `ak-outpost-mailcow-ldap` Deployment and token Secret are gone (`kubectl -n authentik get deployment,secret ak-outpost-mailcow-ldap --ignore-not-found`). If cleanup fails, remove those two named resources after confirming the outpost is gone.
4. Remove the `mailcow-ldap` application and provider, the dedicated `mailcow-ldap-bind` flow and its three `mailcow-ldap-*` stages, and the `app_mailcow_ldap` group. Revoke any search credentials and app passwords created for this integration. Do not remove the shared Kubernetes integration, shared flows, or Mailcow local accounts.
