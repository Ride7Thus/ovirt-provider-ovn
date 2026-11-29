# Python 3.12 build of sortedcontainers for el8 and el9, where the distribution has
# Python 3.12 but no sortedcontainers for it. el10 uses its own python3-sortedcontainers.
%global python3_pkgversion 3.12
%global pypi_name sortedcontainers

Name:           python%{python3_pkgversion}-sortedcontainers
Version:        2.4.0
Release:        1%{?dist}
Summary:        Sorted List, Sorted Dict and Sorted Set
License:        Apache-2.0
URL:            https://grantjenks.com/docs/sortedcontainers/
Source0:        https://files.pythonhosted.org/packages/source/s/%{pypi_name}/%{pypi_name}-%{version}.tar.gz
BuildArch:      noarch

%if 0%{?rhel} == 8
BuildRequires:  python%{python3_pkgversion}-rpm-macros
%endif
BuildRequires:  python%{python3_pkgversion}-devel
BuildRequires:  python%{python3_pkgversion}-setuptools

Requires:       python%{python3_pkgversion}

Provides:       python%{python3_pkgversion}dist(%{pypi_name}) = %{version}

%description
Sorted Containers is a pure-Python implementation of sorted
collections: SortedList, SortedDict and SortedSet.

%prep
%autosetup -n %{pypi_name}-%{version}

%build
%py3_build

%install
%py3_install

%files
%license LICENSE
%doc README.rst
%{python3_sitelib}/sortedcontainers/
%{python3_sitelib}/sortedcontainers-%{version}-py%{python3_version}.egg-info/

%changelog
* Sun Nov 29 2026 ovirt-provider-ovn maintainers - 2.4.0-1
- Python 3.12 build for el8 and el9
