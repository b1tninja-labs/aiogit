"""Publish aiogit to PyPI.

This script helps with the publication process:
1. Builds the package
2. Checks the package
3. Optionally uploads to Test PyPI
4. Optionally uploads to Production PyPI

Usage:
    python publish.py              # Build and check only
    python publish.py --test       # Build, check, and upload to Test PyPI
    python publish.py --production # Build, check, and upload to Production PyPI
"""

import argparse
import subprocess
import sys
from pathlib import Path


def run_command(cmd: list[str], description: str) -> bool:
    """Run a command and report success or failure."""
    print(f"\n{'='*60}")
    print(f"{description}")
    print(f"{'='*60}")
    print(f"Command: {' '.join(cmd)}\n")
    
    result = subprocess.run(cmd)
    
    if result.returncode == 0:
        print(f"\n✓ {description} - SUCCESS")
        return True
    else:
        print(f"\n✗ {description} - FAILED")
        return False


def _dist_files() -> list[str]:
    """The built files, expanded here because no shell is involved."""
    return sorted(str(path) for path in Path("dist").glob("*"))


def clean_build() -> bool:
    """Clean previous build artifacts."""
    print("\nCleaning previous build artifacts...")
    
    import shutil
    
    for path in ['dist', 'build']:
        if Path(path).exists():
            shutil.rmtree(path)
            print(f"  Removed {path}/")
    
    for egg_info in Path('.').glob('*.egg-info'):
        shutil.rmtree(egg_info)
        print(f"  Removed {egg_info}/")
    
    return True


def build_package() -> bool:
    """Build the package."""
    return run_command(
        [sys.executable, "-m", "build"],
        "Building package"
    )


def check_package() -> bool:
    """Check the package with twine."""
    return run_command(
        [sys.executable, "-m", "twine", "check", *_dist_files()],
        "Checking package"
    )


def upload_test_pypi() -> bool:
    """Upload to Test PyPI."""
    response = input("\nUpload to Test PyPI? (yes/no): ")
    if response.lower() != 'yes':
        print("Skipping Test PyPI upload")
        return True
    
    return run_command(
        [sys.executable, "-m", "twine", "upload", "--repository", "testpypi", *_dist_files()],
        "Uploading to Test PyPI"
    )


def upload_production() -> bool:
    """Upload to Production PyPI."""
    response = input("\n⚠️  Upload to PRODUCTION PyPI? (yes/no): ")
    if response.lower() != 'yes':
        print("Skipping Production PyPI upload")
        return True
    
    print("\n⚠️  WARNING: This will publish to the real PyPI!")
    print("Make sure you have tested on Test PyPI first.")
    
    response = input("Are you sure? (yes/no): ")
    if response.lower() != 'yes':
        print("Cancelled")
        return True
    
    return run_command(
        [sys.executable, "-m", "twine", "upload", *_dist_files()],
        "Uploading to Production PyPI"
    )


def main():
    # The status lines use check marks; a Windows console in a legacy code page would raise on them.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Publish aiogit to PyPI")
    parser.add_argument(
        '--test',
        action='store_true',
        help='Upload to Test PyPI'
    )
    parser.add_argument(
        '--production',
        action='store_true',
        help='Upload to Production PyPI'
    )
    parser.add_argument(
        '--clean',
        action='store_true',
        help='Clean build artifacts before building'
    )
    
    args = parser.parse_args()
    
    print("="*60)
    print("aiogit PyPI Publication Script")
    print("="*60)
    
    # Clean if requested
    if args.clean:
        if not clean_build():
            sys.exit(1)
    
    # Build
    if not build_package():
        sys.exit(1)
    
    # Check
    if not check_package():
        sys.exit(1)
    
    # Upload
    if args.test:
        if not upload_test_pypi():
            sys.exit(1)
    
    if args.production:
        if not upload_production():
            sys.exit(1)
    
    if not args.test and not args.production:
        print("\n" + "="*60)
        print("Package built and checked successfully!")
        print("="*60)
        print("\nNext steps:")
        print("  1. Test installation locally:")
        print("     pip install dist/aiogit-*.whl")
        print("\n  2. Upload to Test PyPI:")
        print("     python publish.py --test")
        print("\n  3. Upload to Production PyPI:")
        print("     python publish.py --production")
        print("\nOr see PUBLISHING.md for detailed instructions.")
    
    print("\n✓ Done!")


if __name__ == '__main__':
    main()