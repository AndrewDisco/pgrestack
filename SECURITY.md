# Security

## Supported versions

Fixes go into the latest release only.

## Reporting a problem

Please do not put the details of a vulnerability in a public issue. If the [Security tab](https://github.com/AndrewDisco/pgrestack/security) offers "Report a vulnerability", use that. Otherwise open an issue that only says you have a security report, and we will agree on a private way to share it.

Include the pgrestack and PostgreSQL versions and a short SQL script that shows the problem.

## What counts

Examples of things worth reporting:

- A recreated view, function or policy ends up with more access than it had before, and `apply` commits it.
- An object name or definition in the database makes pgrestack run SQL that it should not.
- pgrestack prints or stores a password from the connection string.

## Good to know

- pgrestack runs your change script as it is, with the rights of the role you connect with. Only run scripts you trust.
- Use a role that owns the objects involved instead of a superuser where you can.
- `plan` uses a read only transaction. `check` runs everything and rolls back, but side effects outside the transaction, such as sequence values or calls to other systems, are not undone.
