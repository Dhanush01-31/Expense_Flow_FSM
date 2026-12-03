from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand

User = get_user_model()

ROLE_GROUPS = [
    "L1_Approver",
    "L2_Approver",
    "L3_Approver",
    "L4_Approver",
    "Finance_Approver",
]

DEMO_USERS = [
    ("emp1", "emp1@example.com", "pass1234", []),
    ("emp2", "emp2@example.com", "pass1234", []),
    ("l1_lead", "l1@example.com", "pass1234", ["L1_Approver"]),
    ("l2_manager", "l2@example.com", "pass1234", ["L2_Approver"]),
    ("l3_director", "l3@example.com", "pass1234", ["L3_Approver"]),
    ("l4_vp", "l4@example.com", "pass1234", ["L4_Approver"]),
    ("finance_admin", "finance@example.com", "pass1234", ["Finance_Approver"]),
]


class Command(BaseCommand):
    help = "Sets up standard approval groups and demo accounts for learning django-fsm-2."

    def handle(self, *args, **options):
        # 1. Create approval groups
        created_groups = {}
        for group_name in ROLE_GROUPS:
            group, created = Group.objects.get_or_create(name=group_name)
            created_groups[group_name] = group
            if created:
                self.stdout.write(self.style.SUCCESS(f"Created group: {group_name}"))

        # 2. Create demo users
        for username, email, password, groups in DEMO_USERS:
            user, created = User.objects.get_or_create(
                username=username,
                defaults={"email": email, "is_staff": True if groups else False},
            )
            user.set_password(password)
            user.save()
            for grp_name in groups:
                user.groups.add(created_groups[grp_name])
            status = "Created" if created else "Updated password for"
            self.stdout.write(self.style.SUCCESS(f"{status} user '{username}' (roles: {groups or 'Employee'})"))

        # 3. Create Superuser if not present
        if not User.objects.filter(username="admin").exists():
            admin_user = User.objects.create_superuser("admin", "admin@example.com", "admin1234")
            for grp in created_groups.values():
                admin_user.groups.add(grp)
            self.stdout.write(self.style.SUCCESS("Created superuser 'admin' (password: admin1234)"))

        self.stdout.write(self.style.SUCCESS("\nSetup completed successfully!"))

