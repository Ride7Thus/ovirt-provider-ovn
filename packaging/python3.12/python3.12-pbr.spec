# Python 3.12 build of pbr for el8 and el9, where the distribution has
# Python 3.12 but no pbr for it. el10 uses its own python3-pbr.
%global python3_pkgversion 3.12
%global pypi_name pbr

Name:           python%{python3_pkgversion}-pbr
Version:        7.0.3
Release:        1%{?dist}
Summary:        Python Build Reasonableness
License:        Apache-2.0
URL:            https://docs.openstack.org/pbr/
Source0:        https://files.pythonhosted.org/packages/source/p/%{pypi_name}/%{pypi_name}-%{version}.tar.gz
BuildArch:      noarch

%if 0%{?rhel} == 8
BuildRequires:  python%{python3_pkgversion}-rpm-macros
%endif
BuildRequires:  python%{python3_pkgversion}-devel
BuildRequires:  python%{python3_pkgversion}-setuptools

Requires:       python%{python3_pkgversion}
Requires:       python%{python3_pkgversion}-setuptools
Provides:       python%{python3_pkgversion}dist(%{pypi_name}) = %{version}

%description
pbr is a setuptools plugin that manages setuptools packaging
consistently, as used by the OpenStack projects.

%prep
%autosetup -n %{pypi_name}-%{version}

%build
export PBR_VERSION=%{version}
%py3_build

%install
export PBR_VERSION=%{version}
%py3_install
# /usr/bin/pbr belongs to the distribution python3-pbr
rm -f %{buildroot}%{_bindir}/pbr

%files
%license LICENSE
%doc README.rst
%{python3_sitelib}/pbr/
%{python3_sitelib}/pbr-%{version}-py%{python3_version}.egg-info/

%changelog
* Sun Nov 29 2026 ovirt-provider-ovn maintainers - 7.0.3-1
- Python 3.12 build for el8 and el9
