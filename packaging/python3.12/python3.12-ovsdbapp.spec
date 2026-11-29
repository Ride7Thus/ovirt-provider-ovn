# Python 3.12 build of ovsdbapp for el8 and el9, where the distribution has
# Python 3.12 but no ovsdbapp for it. el10 uses its own python3-ovsdbapp.
%global python3_pkgversion 3.12
%global pypi_name ovsdbapp

Name:           python%{python3_pkgversion}-ovsdbapp
Version:        2.11.0
Release:        1%{?dist}
Summary:        A library for creating OVSDB applications
License:        Apache-2.0
URL:            https://opendev.org/openstack/ovsdbapp
Source0:        https://files.pythonhosted.org/packages/source/o/%{pypi_name}/%{pypi_name}-%{version}.tar.gz
BuildArch:      noarch

%if 0%{?rhel} == 8
BuildRequires:  python%{python3_pkgversion}-rpm-macros
%endif
BuildRequires:  python%{python3_pkgversion}-devel
BuildRequires:  python%{python3_pkgversion}-setuptools
BuildRequires:  python%{python3_pkgversion}-pbr
Requires:       python%{python3_pkgversion}
Requires:       python%{python3_pkgversion}-fixtures >= 3.0.0
Requires:       python%{python3_pkgversion}-netaddr >= 0.10.0
Requires:       python%{python3_pkgversion}-ovs >= 2.10.0
Requires:       python%{python3_pkgversion}-pbr >= 2.0.0
Provides:       python%{python3_pkgversion}dist(%{pypi_name}) = %{version}

%description
ovsdbapp is a library for creating OVSDB applications, with
implementations of the OVN northbound and southbound schemas.
The same version as python3-ovsdbapp on el10.

%prep
%autosetup -n %{pypi_name}-%{version}

%build
export PBR_VERSION=%{version}
%py3_build

%install
export PBR_VERSION=%{version}
%py3_install
# The functional and unit tests of ovsdbapp itself are not needed
rm -rf %{buildroot}%{python3_sitelib}/ovsdbapp/tests

%files
%license LICENSE
%doc README.rst
%{python3_sitelib}/ovsdbapp/
%{python3_sitelib}/ovsdbapp-%{version}-py%{python3_version}.egg-info/

%changelog
* Sun Nov 29 2026 ovirt-provider-ovn maintainers - 2.11.0-1
- Python 3.12 build for el8 and el9
