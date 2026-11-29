# Python 3.12 build of ovs for el8 and el9, where the distribution has
# Python 3.12 but no ovs for it. el10 uses its own python3-ovs.
%global python3_pkgversion 3.12
%global pypi_name ovs

Name:           python%{python3_pkgversion}-ovs
Version:        3.5.4
Release:        1%{?dist}
Summary:        Open vSwitch Python library
License:        Apache-2.0
URL:            https://www.openvswitch.org/
Source0:        https://files.pythonhosted.org/packages/source/o/%{pypi_name}/%{pypi_name}-%{version}.tar.gz
BuildArch:      noarch

%if 0%{?rhel} == 8
BuildRequires:  python%{python3_pkgversion}-rpm-macros
%endif
BuildRequires:  python%{python3_pkgversion}-devel
BuildRequires:  python%{python3_pkgversion}-setuptools

Requires:       python%{python3_pkgversion}
Requires:       python%{python3_pkgversion}-sortedcontainers
Provides:       python%{python3_pkgversion}dist(%{pypi_name}) = %{version}

%description
The Python bindings of Open vSwitch: the OVSDB client library
ovsdbapp is built on.

Built without the ovs._json C extension, which links to libopenvswitch
and is not available for Python 3.12 on el8 and el9. The library then
parses JSON with the json module of the standard library.

%prep
%autosetup -n %{pypi_name}-%{version}
# Drop the C extension, see the description.
sed -i \
    -e '/ext_modules=\[setuptools.Extension/,/extra_link_args=extra_libs)\],/d' \
    -e '/cmdclass={.build_ext.: try_build_ext},/d' \
    setup.py
grep -q ext_modules= setup.py && exit 1 || :

%build
%py3_build

%install
%py3_install
# ovs-flowviz needs extras (click, rich, graphviz) that are not packaged
rm -f %{buildroot}%{_bindir}/ovs-flowviz

%files
%doc README.rst
%{python3_sitelib}/ovs/
%{python3_sitelib}/ovs-%{version}-py%{python3_version}.egg-info/

%changelog
* Sun Nov 29 2026 ovirt-provider-ovn maintainers - 3.5.4-1
- Python 3.12 build for el8 and el9
