# Security Policy

## Supported versions

Security fixes are made for the latest release and for `main`. Older releases
do not get their own fixes; update through **Tools > Addon Manager**.

| Version | Supported |
| ------- | --------- |
| latest release (0.8.x) | yes |
| older | no |

## Reporting a problem

**Please do not open a public issue for a security problem.**

Go to the
[Security tab](https://github.com/iamahsanmehmood/freecad-openskp/security) and
click **Report a vulnerability**. Only you and the maintainers can see the
report, so nothing is public before a fix is out.

Please include the versions of the add-on, openskp and FreeCAD, a small `.skp`
file or a few steps that show the problem, and what you expected instead.

## What belongs here

The add-on opens `.skp` files that people get from others, so a file must never
be able to do more than show a model. Reports of particular interest:

- a file that makes the add-on run code, or read or write files it should not;
- a file that uses up all memory or never finishes;
- a crash of FreeCAD while opening a file.

The add-on does not use the network and starts no other programs. The file
format itself is read and written by
[openskp](https://github.com/iamahsanmehmood/openskp). If the problem is there,
please report it in [its Security tab](https://github.com/iamahsanmehmood/openskp/security);
if you are not sure, report it here and we will sort it out.
