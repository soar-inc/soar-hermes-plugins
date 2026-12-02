"""Ask Dev voice integration for Hermes."""


def register(ctx):
    from hermes_constants import get_hermes_home

    if get_hermes_home().name == "long-horizon":
        from .server import serve, setup

        ctx.register_cli_command(
            name="apple-watch",
            help="Serve the private Ask Dev voice endpoint",
            setup_fn=setup,
            handler_fn=serve,
        )
