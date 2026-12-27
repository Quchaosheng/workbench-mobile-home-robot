from setuptools import setup

package_name = "workbench_bringup"

setup(
    name=package_name,
    version="2.0.0",
    packages=[package_name],
    data_files=[
        ("share/ament_index/resource_index/packages", [f"resource/{package_name}"]),
        (f"share/{package_name}", ["package.xml"]),
        (f"share/{package_name}/launch", ["launch/robot.launch.py"]),
    ],
    install_requires=["setuptools"],
    zip_safe=True,
    maintainer="Integration Owner",
    maintainer_email="noreply@example.com",
    description="One bringup entry point for the Workbench household robot (Issue #544).",
    license="Apache-2.0",
    tests_require=["pytest"],
    entry_points={
        "console_scripts": [
            "workbench_bringup_preflight = workbench_bringup.plan:main",
        ],
    },
)
