# Security

This document applies to vidi as released at
<https://github.com/affaan-git/vidi> and on PyPI as git-vidi (the "official
releases"). It does not apply to modified versions or to copies obtained elsewhere.

If a repository can cause vidi, while vidi is used on it, to run code from the
repository, create, change, or delete files, show the contents of files outside
the repository, access the network, or stop responding to input, this should be
reported privately as a potential security issue. This excludes vidi reading,
showing, or writing its own settings. Issues within other software, including
but not limited to git, Python, Textual, the terminal, and the operating system,
should be reported to the respective project. Issues that require anything other
than a repository and the use of vidi on it, including but not limited to prior
access to or control of the user's account, settings (including vidi's),
environment, or system, are out of scope.

## Reporting

Issues confirmed in the latest official release should be reported through
"Report a vulnerability" on the Security tab of <https://github.com/affaan-git/vidi>.
Reports may be reviewed as time permits. No response, update, fix, or timeline is
promised. Submitting a report does not create any agreement or obligation.

## Security fixes

Security fixes, if any, are provided only in new official releases. Warranty and
liability are disclaimed as stated in sections 15 and 16 of the GNU General
Public License version 3 in `LICENSE`. Components of vidi that originate from
other projects are subject to their own licenses.
