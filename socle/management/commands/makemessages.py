"""`makemessages` de Django, qui relève aussi les abrégés du projet (`N`, `NN`, `NP`)."""

from django.core.management.commands import makemessages


class Command(makemessages.Command):
    xgettext_options = [*makemessages.Command.xgettext_options, "--keyword=N", "--keyword=NN:1,2", "--keyword=NP:1c,2"]
