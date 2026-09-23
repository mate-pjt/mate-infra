from dataclasses import dataclass


@dataclass(frozen=True)
class DeploymentContext:
    stack: str
    region: str

    def resource_name(self, resource: str) -> str:
        return f"mate-{self.stack}-{resource}"

    def resource_tags(self, resource: str) -> dict[str, str]:
        return {
            "Project": "mate",
            "Environment": self.stack,
            "ManagedBy": "Pulumi",
            "Name": self.resource_name(resource),
        }
