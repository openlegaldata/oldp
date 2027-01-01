from django.apps import AppConfig


class MCPConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "oldp.apps.mcp"
    verbose_name = "MCP Server"

    def ready(self):
        """Name the server, drop disabled tools, add titles and hints to the rest.

        The toolsets are discovered and registered first: the ``mcp`` module
        of every installed app is imported.
        """
        from oldp.apps.mcp import server

        server.init()

        from oldp.apps.mcp.annotations import (
            apply_server_identity,
            apply_tool_annotations,
            remove_disabled_tools,
        )

        apply_server_identity()
        remove_disabled_tools()
        apply_tool_annotations()
