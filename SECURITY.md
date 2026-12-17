# Security policy

## Reporting a vulnerability

Do not open a public issue for a security problem. Report it privately, in one of two ways:

- the **Report a vulnerability** button of the **Security** tab of this repository (GitHub
  private vulnerability reporting);
- an email to contact@arolo-solutions.com, with "NetStudio security" in the subject.

Give the version or commit, what an attacker can do, and the steps to reproduce. We answer
within 5 working days, keep you informed until the fix is released, and credit you in the
release notes unless you prefer not.

## Supported versions

Only the latest release gets security fixes.

## Scope

NetStudio runs labs on shared hosts. In scope, among others: access to a lab, a node, a
configuration, a capture or a secret without the right role or share; a lab that reaches another
lab or the host; a daemon credential or API token that is leaked or accepted when it should not
be; code execution on the server or on a lab host from the web interface, the API or a daemon.

Out of scope: the lab gateway gives the web apps of running labs an address with no access check,
by design (administrator guide, section 2.4b); vulnerabilities of the network operating systems
that run inside the labs.
