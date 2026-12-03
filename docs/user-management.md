# User management

There is no open sign-up: an admin creates every account. Users are stored in
the database. There are three ways to manage them:

- the **Users** page in the web app, for admins;
- the **admin CLI**, from the command line;
- the **`admin:` entry in `config.yaml`**, which creates the first admin.

Every user can change their own password under **Account → Settings** (the
person icon) in the web app.

## The first admin

Put an `admin:` entry in `config.yaml`:

```yaml
admin:
  username: admin
  password_hash: "$2b$12$...."
```

Make the hash with `hash-password` (see [below](#generating-a-password-hash)).

On **every startup**:

- if this user does not exist, it is created with this password hash, as an admin;
- if it exists, it is made an admin again if needed. Its password is **not**
  changed, so a password changed in the web app stays.

So the user named here is always an admin after a restart, even if another
admin took the role away. If you delete this user, it comes back on the next
restart, with the password hash from the file.

To make an existing user the first admin, put their username here; you can
leave `password_hash` empty then.

## Users page (admins)

Admins see a cog icon in the top bar: the **Admin** menu. Under
**Admin → Users** you can:

- **add a user:** a username, a password (typed twice) and, if wanted, a
  Telegram ID and the admin role;
- **change a user:** set or clear the Telegram ID, give or take the admin role,
  or set a new password (leave the password empty to keep it);
- **delete a user:** this also deletes **all their transcripts**. The button
  needs a second click to confirm.

Some rules keep the app usable:

- you can't delete your own account or take away your own admin role;
- there is always at least one admin;
- you change your own password under **Account → Settings**, which asks for your current
  password;
- a password needs at least 12 characters, with at least one uppercase letter,
  one lowercase letter and one digit (other characters are allowed too). It can
  be at most 72 bytes, the bcrypt limit. Passwords from before this rule keep
  working until they are changed;
- a Telegram ID can belong to one user only.

A Telegram ID lets that person use the Telegram bot. See
[configuration.md](configuration.md#telegram-bot-optional).

## Admin CLI

```bash
docker compose exec transcryber python -m app.cli create-user <name> [--admin] [--telegram-id <id>]
docker compose exec transcryber python -m app.cli list-users
docker compose exec transcryber python -m app.cli set-password <name>
docker compose exec transcryber python -m app.cli delete-user <name>   # also deletes their transcripts
docker compose exec transcryber python -m app.cli hash-password        # print a hash for config.yaml
```

The CLI follows the same rules as the web app (`hash-password` too), except that it can change
anyone's password without the old one. It is useful when nobody can sign in
as an admin any more.

`create-user` and `set-password` take the password in three ways:

- **Interactive (default):** asks twice, with hidden input.
  ```bash
  docker compose exec transcryber python -m app.cli create-user alice
  ```
- **From stdin (`--password-stdin`):** does not show up in shell history or `ps`.
  One trailing newline is removed, so `echo` and `printf` both work.
  ```bash
  printf '%s' 's3cret-password' | docker compose exec -T transcryber \
    python -m app.cli create-user alice --password-stdin
  ```
  Note the `-T` on `exec`: it turns off the pseudo-TTY so the pipe reaches stdin.
- **Flag (`--password`):** easy, but visible in shell history and `ps`. Use it
  only on a trusted, single-user machine.

## Upgrading from the `users:` list

Older versions kept users in a `users:` list in `config.yaml`, which reset
their passwords on every startup. On the first start of this version, that list
is copied into the database **once**:

- users that don't exist yet are created with their password hash;
- a `telegram_id` is copied to the user's account (unless it already has one,
  or the ID belongs to someone else);
- existing passwords are not changed.

Imported users are **not** admins. After that the list is ignored, and the
log asks you to remove it. To get an admin, add an `admin:` entry (see above)
with the name of an existing user, or run
`app.cli create-user <name> --admin`.

## Generating a password hash

Passwords are stored as bcrypt hashes. Generate one with the app:

```bash
docker compose run --rm transcryber python -m app.cli hash-password
```

Or, without the image, with `htpasswd` (from `apache2-utils`). `-C 12` matches
the cost the app uses:

```bash
htpasswd -bnBC 12 "" 'your-password' | tr -d ':\n'
```
