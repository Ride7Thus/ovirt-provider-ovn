CONTAINER_CMD = podman

prefix := ovirt
types := ovn-controller ovirt-provider-ovn ovirt-provider-ovn-tests

.PHONY: all $(types)

all: $(types)

$(types):
	for variant in \
		"quay.io/almalinuxorg/almalinux:9 rhel-9-x86_64 almalinux-9" \
	; do \
		set -- $$variant; \
		base_image=$$1; copr_chroot=$$2; tag=$$3; \
		cd $@; \
		$(CONTAINER_CMD) build --no-cache --rm \
			--build-arg BASE_IMAGE=$$base_image \
			--build-arg COPR_CHROOT=$$copr_chroot \
			-t $(prefix)/$@:$$tag -f Dockerfile . || exit $$?; \
		cd -; \
	done
