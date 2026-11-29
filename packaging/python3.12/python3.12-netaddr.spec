# Python 3.12 build of netaddr for el8 and el9, where the distribution has
# Python 3.12 but no netaddr for it. el10 uses its own python3-netaddr.
%global python3_pkgversion 3.12
%global pypi_name netaddr

Name:           python%{python3_pkgversion}-netaddr
Version:        1.3.0
Release:        1%{?dist}
Summary:        A network address manipulation library for Python
License:        BSD-3-Clause
URL:            https://github.com/netaddr/netaddr
Source0:        https://files.pythonhosted.org/packages/source/n/%{pypi_name}/%{pypi_name}-%{version}.tar.gz
BuildArch:      noarch

%if 0%{?rhel} == 8
BuildRequires:  python%{python3_pkgversion}-rpm-macros
%endif
BuildRequires:  python%{python3_pkgversion}-devel
BuildRequires:  python%{python3_pkgversion}-setuptools

Requires:       python%{python3_pkgversion}

Provides:       python%{python3_pkgversion}dist(%{pypi_name}) = %{version}

%description
netaddr is a Python library for representing and manipulating
network addresses: IPv4, IPv6, CIDR, ranges and MAC addresses.

%prep
%autosetup -n %{pypi_name}-%{version}
# Only pyproject.toml upstream: a setup.py lets %%py3_build drive the
# build with the setuptools the distribution has.
echo "from setuptools import setup; setup()" > setup.py

%build
%py3_build

%install
%py3_install
# /usr/bin/netaddr belongs to the distribution python3-netaddr
rm -f %{buildroot}%{_bindir}/netaddr

%files
%license LICENSE.rst
%doc README.rst
%{python3_sitelib}/netaddr/
%{python3_sitelib}/netaddr-%{version}-py%{python3_version}.egg-info/

%changelog
* Sun Nov 29 2026 ovirt-provider-ovn maintainers - 1.3.0-1
- Python 3.12 build for el8 and el9
