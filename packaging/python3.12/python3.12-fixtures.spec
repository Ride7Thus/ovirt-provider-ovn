# Python 3.12 build of fixtures for el8 and el9, where the distribution has
# Python 3.12 but no fixtures for it. el10 uses its own python3-fixtures.
%global python3_pkgversion 3.12
%global pypi_name fixtures

Name:           python%{python3_pkgversion}-fixtures
Version:        4.2.2
Release:        1%{?dist}
Summary:        Fixtures, reusable state for writing clean tests and more
License:        Apache-2.0 OR BSD-3-Clause
URL:            https://github.com/testing-cabal/fixtures
Source0:        https://files.pythonhosted.org/packages/source/f/%{pypi_name}/%{pypi_name}-%{version}.tar.gz
BuildArch:      noarch

%if 0%{?rhel} == 8
BuildRequires:  python%{python3_pkgversion}-rpm-macros
%endif
BuildRequires:  python%{python3_pkgversion}-devel
BuildRequires:  python%{python3_pkgversion}-setuptools
BuildRequires:  python%{python3_pkgversion}-pbr
Requires:       python%{python3_pkgversion}
Requires:       python%{python3_pkgversion}-pbr >= 5.7.0
Provides:       python%{python3_pkgversion}dist(%{pypi_name}) = %{version}

%description
Fixtures provides a Python contract for reusable state and support
logic, primarily for unit testing. ovsdbapp uses it at runtime.

%prep
%autosetup -n %{pypi_name}-%{version}

%build
export PBR_VERSION=%{version}
%py3_build

%install
export PBR_VERSION=%{version}
%py3_install

%files
%license COPYING Apache-2.0 BSD
%doc README.rst
%{python3_sitelib}/fixtures/
%{python3_sitelib}/fixtures-%{version}-py%{python3_version}.egg-info/

%changelog
* Sun Nov 29 2026 ovirt-provider-ovn maintainers - 4.2.2-1
- Python 3.12 build for el8 and el9
