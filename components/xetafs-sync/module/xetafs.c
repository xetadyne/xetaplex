// SPDX-License-Identifier: GPL-2.0-only
/*
 * xetafs: Ubuntu shiftfs modified by xetadyne. See PROVENANCE.
 * Modification dates in 2026 (MM-DD): 07-05, 07-07, 07-18, 08-12, 08-14,
 * 09-05, 09-22, 09-23, 10-07, 10-09, 11-26, 11-27, 11-28, 12-01, 12-02,
 * 12-04, 12-05, 12-09, 12-16, 12-17, 12-23, 12-27. See PROVENANCE for the
 * changes.
 */

#include <linux/capability.h>
#include <linux/ctype.h>
#include <linux/poll.h>
#include <linux/cred.h>
#include <linux/mount.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/fs_context.h>
#include <linux/fs_parser.h>
#include <linux/namei.h>
#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/backing-file.h>
#include <linux/seq_file.h>
#include <linux/statfs.h>
#include <linux/slab.h>
#include <linux/user_namespace.h>
#include <linux/uidgid.h>
#include <linux/xattr.h>
#include <linux/uio.h>
#include <linux/pagemap.h>
#include <linux/splice.h>
#include <linux/miscdevice.h>
#include <linux/completion.h>
#include <linux/kref.h>
#include <linux/list.h>
#include <linux/wait.h>
#include <linux/jiffies.h>
#include <linux/uaccess.h>
#include <linux/ioctl.h>

/* Filesystem identifier returned by statfs to the replica endpoint. */
#define XETAFS_SUPER_MAGIC 0x78657461

static struct file_system_type xetafs_type;

/* The mount parser requires an explicit presentation. */
enum xetafs_ownership {
	XETAFS_OWN_FIXED,
	XETAFS_OWN_DYNAMIC,
};

/* Bounds for synchronized lock creates, fixed for a mount's lifetime. */
#define XETAFS_LOCK_TIMEOUT_MS 5000
#define XETAFS_MAX_LOCK_PATTERNS 32
#define XETAFS_MAX_LOCK_PATTERN_BYTES 1024
#define XETAFS_MAX_LOCK_NAME_BYTES 64

/* Each entry points into the shared, immutable storage below. */
struct xetafs_lock_pattern {
	const char *name;
	u8 len;
	bool suffix;
};

/* Allocated only for mounts that arbitrate exclusive creates. */
struct xetafs_lock_set {
	unsigned int count;
	struct xetafs_lock_pattern patterns[XETAFS_MAX_LOCK_PATTERNS];
	char storage[];
};

struct xetafs_super_info {
	struct vfsmount *mnt;
	/* creds of process who created the super block */
	const struct cred *creator_cred;
	/* Stored owner for new objects, prepared once for this mount. */
	const struct cred *storage_cred;
	unsigned long supplied_options;
	/* ownership presentation mode (own= mount option) */
	enum xetafs_ownership own;
	/* fixed presentation pair (own=fixed:<uid>:<gid>) */
	kuid_t fixed_kuid;
	kgid_t fixed_kgid;
	/* canonical backing-store owner for fixed/dynamic creates */
	kuid_t canonical_kuid;
	kgid_t canonical_kgid;
	/* Final-component lock patterns, or NULL for purely local creates. */
	struct xetafs_lock_set *locks;
	/* Top-level directory that bounds arbitration, set exactly with locks. */
	const char *lock_root;
	/*
	 * Registration id handed out by the XETAFS_IOC_REGISTER ioctl; zero
	 * until the mount is registered. Guarded by xetafs_upcall_lock.
	 */
	u32 mount_id;
};

static void xetafs_fill_inode(struct inode *inode, unsigned long ino,
			       umode_t mode, dev_t dev, struct dentry *dentry);

enum {
	OPT_OWN,
	OPT_LOCKROOT,
	OPT_LOCKPATHS,
	OPT_CANONICAL,
};

/* Global filesystem options. */
static const struct fs_parameter_spec xetafs_parameters[] = {
	fsparam_string("own", OPT_OWN),
	fsparam_string("lockroot", OPT_LOCKROOT),
	fsparam_string("lockpaths", OPT_LOCKPATHS),
	fsparam_string("canonical", OPT_CANONICAL),
	{}
};

/*
 * Parses a "<uid>:<gid>" pair into kernel ids in the mounter's namespace.
 * Returns 0 on success and -EINVAL on malformed input or ids that do not
 * map into the current user namespace.
 */
static int xetafs_parse_ugid_pair(const char *s, kuid_t *kuid, kgid_t *kgid)
{
	u32 uid = 0, gid = 0;
	unsigned int i;

	/* Reject overflow and signs rather than truncating a requested owner. */
	for (i = 0; i < 2; i++) {
		u32 *id = i ? &gid : &uid;

		if (*s < '0' || *s > '9')
			return -EINVAL;
		while (*s >= '0' && *s <= '9') {
			u32 digit = *s++ - '0';

			if (*id > (U32_MAX - digit) / 10)
				return -EINVAL;
			*id = *id * 10 + digit;
		}
		if ((!i && *s++ != ':') || (i && *s))
			return -EINVAL;
	}

	*kuid = make_kuid(current_user_ns(), uid);
	*kgid = make_kgid(current_user_ns(), gid);
	if (!uid_valid(*kuid) || !gid_valid(*kgid))
		return -EINVAL;

	return 0;
}

/*
 * Parses the own= mode selector. "fixed:<uid>:<gid>" carries its
 * presentation pair inline; "dynamic" takes no arguments.
 */
static int xetafs_parse_own_option(struct xetafs_super_info *sbinfo,
				    const char *arg)
{
	if (strcmp(arg, "dynamic") == 0) {
		sbinfo->own = XETAFS_OWN_DYNAMIC;
		return 0;
	}

	if (strncmp(arg, "fixed:", strlen("fixed:")) == 0) {
		int err = xetafs_parse_ugid_pair(arg + strlen("fixed:"),
						 &sbinfo->fixed_kuid,
						 &sbinfo->fixed_kgid);
		if (err)
			return err;

		sbinfo->own = XETAFS_OWN_FIXED;
		return 0;
	}

	return -EINVAL;
}

static const struct cred *xetafs_override_creds(const struct super_block *sb)
{
	struct xetafs_super_info *sbinfo = sb->s_fs_info;

	return override_creds(sbinfo->creator_cred);
}

static void xetafs_copyattr(struct inode *from, struct inode *to)
{
	const unsigned int flags = S_SYNC | S_IMMUTABLE | S_APPEND | S_NOATIME;
	struct xetafs_super_info *sbinfo = to->i_sb->s_fs_info;

	/* getattr reports the lower mode. VFS execution and sticky-directory
	 * decisions use the presentation's cached inode.
	 */
	to->i_uid = sbinfo->own == XETAFS_OWN_FIXED ? sbinfo->fixed_kuid : from->i_uid;
	to->i_gid = sbinfo->own == XETAFS_OWN_FIXED ? sbinfo->fixed_kgid : from->i_gid;
	to->i_mode = from->i_mode;
	if (!S_ISDIR(to->i_mode))
		to->i_mode &= ~(S_ISUID | S_ISGID);
	else if (sbinfo->own == XETAFS_OWN_DYNAMIC)
		to->i_mode &= ~S_ISVTX;
	set_nlink(to, from->i_nlink);
	/* Preserve lower storage-private flags exclusively on the lower inode. */
	inode_set_flags(to, from->i_flags & flags, flags);
	inode_set_atime_to_ts(to, inode_get_atime(from));
	inode_set_mtime_to_ts(to, inode_get_mtime(from));
	inode_set_ctime_to_ts(to, inode_get_ctime(from));
	i_size_write(to, i_size_read(from));
}

static void xetafs_file_accessed(struct file *file)
{
	struct inode *upperi, *loweri;

	if (file->f_flags & O_NOATIME)
		return;

	upperi = file_inode(file);
	loweri = upperi->i_private;

	if (!loweri)
		return;

	inode_set_mtime_to_ts(upperi, inode_get_mtime(loweri));
	inode_set_ctime_to_ts(upperi, inode_get_ctime(loweri));

	touch_atime(&file->f_path);
}

/*
 * Accepts the name of one directory directly below the mount root. Its narrow
 * ASCII byte set needs no escaping in mount options or mountinfo.
 */
static int xetafs_parse_lockroot(struct xetafs_super_info *sbinfo,
				 struct fs_parameter *param)
{
	const char *name = param->string;
	size_t i;

	if (!param->size || param->size > NAME_MAX || !strcmp(name, ".") ||
	    !strcmp(name, ".."))
		return -EINVAL;
	for (i = 0; i < param->size; i++) {
		char c = name[i];

		if (!isascii(c) ||
		    (!isalnum(c) && c != '.' && c != '_' && c != '-'))
			return -EINVAL;
	}

	/* The mount now owns the string, so the caller must not free it. */
	sbinfo->lock_root = name;
	param->string = NULL;
	return 0;
}

/* Parse once so an ordinary create only compares its last component. */
static int xetafs_parse_lockpaths(struct xetafs_super_info *sbinfo,
				  const char *value, size_t len)
{
	struct xetafs_lock_set *set;
	char *rest, *pattern;
	unsigned int i;

	if (sbinfo->locks || !len || len > XETAFS_MAX_LOCK_PATTERN_BYTES ||
	    memchr(value, '\0', len))
		return -EINVAL;

	set = kmalloc(struct_size(set, storage, len + 1), GFP_KERNEL);
	if (!set)
		return -ENOMEM;
	set->count = 0;
	memcpy(set->storage, value, len);
	set->storage[len] = '\0';
	rest = set->storage;

	/* Split only at mount time and preserve the exact match bytes. */
	while ((pattern = strsep(&rest, ":"))) {
		bool suffix = pattern[0] == '*';
		const char *name = pattern + suffix;
		size_t name_len = strlen(name);

		if (!name_len || name_len > XETAFS_MAX_LOCK_NAME_BYTES ||
		    set->count == XETAFS_MAX_LOCK_PATTERNS)
			goto invalid;
		for (i = 0; i < name_len; i++) {
			u8 c = name[i];

			if (c < ' ' || c == 0x7f || strchr("/,*\\", c))
				goto invalid;
		}
		for (i = 0; i < set->count; i++)
			if (set->patterns[i].suffix == suffix &&
			    !strcmp(set->patterns[i].name, name))
				goto invalid;
		set->patterns[set->count++] = (struct xetafs_lock_pattern){
			.name = name, .len = name_len, .suffix = suffix,
		};
	}
	sbinfo->locks = set;
	return 0;

invalid:
	kfree(set);
	return -EINVAL;
}

/* Match bytes before resolving a path or allocating an upcall request. */
static bool xetafs_lock_matches(const struct xetafs_lock_set *set,
				const struct qstr *component)
{
	unsigned int i;

	if (!set)
		return false;
	for (i = 0; i < set->count; i++) {
		const struct xetafs_lock_pattern *pattern = &set->patterns[i];

		if (component->len < pattern->len ||
		    (component->len != pattern->len && !pattern->suffix))
			continue;
		if (!memcmp(component->name + component->len - pattern->len,
			    pattern->name, pattern->len))
			return true;
	}
	return false;
}

/* Parses one mount option through the kernel's common mount API. */
static int xetafs_parse_param(struct fs_context *fc,
			      struct fs_parameter *param)
{
	struct xetafs_super_info *sbinfo = fc->fs_private;
	struct fs_parse_result result;
	int opt;

	opt = fs_parse(fc, xetafs_parameters, param, &result);
	if (opt < 0)
		return opt;

	if (test_and_set_bit(opt, &sbinfo->supplied_options))
		return -EINVAL;

	switch (opt) {
	case OPT_OWN:
		return xetafs_parse_own_option(sbinfo, param->string);
	case OPT_LOCKROOT:
		return xetafs_parse_lockroot(sbinfo, param);
	case OPT_LOCKPATHS:
		return xetafs_parse_lockpaths(sbinfo, param->string, param->size);
	case OPT_CANONICAL:
		return xetafs_parse_ugid_pair(param->string,
					    &sbinfo->canonical_kuid,
					    &sbinfo->canonical_kgid);
	}

	return 0;
}

/*
 * A stack must always declare both its visible owner and backing owner. Lock
 * patterns and the directory they apply to are meaningful only together.
 */
static int xetafs_validate_options(const struct xetafs_super_info *sbinfo)
{
	const unsigned long *supplied = &sbinfo->supplied_options;

	if (!test_bit(OPT_OWN, supplied) || !test_bit(OPT_CANONICAL, supplied))
		return -EINVAL;
	if (test_bit(OPT_LOCKROOT, supplied) != test_bit(OPT_LOCKPATHS, supplied))
		return -EINVAL;
	return 0;
}

/*
 * O_EXCL upcall transport on /dev/xetafs.
 *
 * A matching exclusive create consults the host when the guest bridge is
 * connected. Disconnected creators use the ordinary lower filesystem.
 */

/* Common native-endian prefix of the REQUEST and OUTCOME records. */
struct xetafs_record_header {
	__u8 type;
	__u8 reserved[3];
	__u32 mount_id;
	__u64 id;
} __packed;

/* A request includes the NUL in its length; an outcome carries the lower errno. */
struct xetafs_upcall_request {
	struct xetafs_record_header header;
	__u16 path_len;
} __packed;

struct xetafs_upcall_outcome {
	struct xetafs_record_header header;
	__s32 error;
} __packed;

#define XETAFS_RECORD_REQUEST 1
#define XETAFS_RECORD_OUTCOME 2

/* Record written by the daemon to deliver a verdict. */
struct xetafs_upcall_verdict {
	__u64 id;
	__u8 verdict;
} __packed;

/* Exclusive-create verdict values. */
#define XETAFS_VERDICT_OK 0
#define XETAFS_VERDICT_EXISTS 1
#define XETAFS_VERDICT_ERROR 2
#define XETAFS_VERDICT_LOCAL 3

/*
 * Device control.
 * XETAFS_IOC_ABI returns the device ABI. XETAFS_IOC_REGISTER registers the
 * xetafs mount whose directory fd is the argument and returns its
 * module-assigned mount id for exclusive-create arbitration.
 */
#define XETAFS_IOC_ABI _IO('x', 0)
#define XETAFS_DEVICE_ABI 1
#define XETAFS_IOC_REGISTER _IO('x', 1)

/* Longest accepted mount-relative upcall path, including the NUL. */
#define XETAFS_UPCALL_PATH_MAX 4096

/* One queued or in-flight exclusive-create arbitration request. */
struct xetafs_upcall {
	/* Ownership passes from the creator to the OUTCOME queue on a grant. */
	struct kref refs;
	struct list_head link;
	u64 id;
	u32 mount_id;
	/* NUL-terminated mount-relative path and its length incl. NUL */
	char *path;
	u16 path_len;
	/* XETAFS_VERDICT_* once delivered; negative while pending */
	int verdict;
	struct completion done;
	/* The opener generation prevents an old result going to a new reader. */
	u64 generation;
	bool reported;
	int create_error;
};

/* Releases an arbitration request after both creator and writer are done. */
static void xetafs_upcall_free(struct kref *refs)
{
	struct xetafs_upcall *up = container_of(refs, struct xetafs_upcall, refs);

	kfree(up->path);
	kfree(up);
}

/* Serializes the reader slot, both queues, and id assignment. */
static DEFINE_MUTEX(xetafs_upcall_lock);
/* Requests queued but not yet read by the daemon. */
static LIST_HEAD(xetafs_upcall_pending);
/* Requests handed to the daemon, awaiting a verdict write. */
static LIST_HEAD(xetafs_upcall_inflight);
/* Wakes the (single) daemon reader when a request is queued. */
static DECLARE_WAIT_QUEUE_HEAD(xetafs_upcall_readq);
/* Whether a daemon currently holds /dev/xetafs open (one opener only). */
static bool xetafs_upcall_reader_open;
/* Identifies the opener that received the request. */
static u64 xetafs_upcall_generation;
/* Monotonic request id source; 0 is never used. */
static u64 xetafs_upcall_next_id = 1;
/* Monotonic mount id source; 0 means "unregistered". */
static u32 xetafs_next_mount_id = 1;

/*
 * Queues one exclusive-create upcall and blocks (killably) for its verdict.
 * Disconnection and timeout return a local create with no outcome to report.
 * Only a consumed grant transfers a request reference to the lower creator.
 */
static int xetafs_oexcl_upcall(struct xetafs_super_info *sbinfo,
				struct dentry *dentry,
				struct xetafs_upcall **granted)
{
	struct xetafs_upcall *up;
	char *buf, *rel;
	size_t rel_len, root_len;
	long wait;
	int err;
	bool host_granted = false;

	/* Offline shares need no allocation or path resolution for a lock. */
	if (!READ_ONCE(xetafs_upcall_reader_open) || !READ_ONCE(sbinfo->mount_id))
		return 0;

	/* Resolve the mount-relative path of the dentry being created. */
	buf = kmalloc(XETAFS_UPCALL_PATH_MAX, GFP_KERNEL);
	if (!buf)
		return -ENOMEM;

	rel = dentry_path_raw(dentry, buf, XETAFS_UPCALL_PATH_MAX);
	if (IS_ERR(rel)) {
		kfree(buf);
		return PTR_ERR(rel) == -ENAMETOOLONG ? -ENAMETOOLONG :
						       PTR_ERR(rel);
	}

	/* Strip the leading '/' so the record is mount-root relative. */
	if (rel[0] == '/')
		rel++;
	/* Only names below the lock root are arbitrated. Everything else on the
	 * mount is created locally, even before the arbiter is ready. The slash
	 * keeps a sibling that merely starts with the root's name outside.
	 */
	root_len = str_has_prefix(rel, sbinfo->lock_root);
	if (!root_len || rel[root_len] != '/') {
		kfree(buf);
		return 0;
	}

	rel_len = strlen(rel) + 1;
	if (rel_len < 2 || rel_len > XETAFS_UPCALL_PATH_MAX) {
		kfree(buf);
		return -ENAMETOOLONG;
	}

	up = kzalloc(sizeof(*up), GFP_KERNEL);
	if (!up) {
		kfree(buf);
		return -ENOMEM;
	}

	up->path = kmemdup(rel, rel_len, GFP_KERNEL);
	kfree(buf);
	if (!up->path) {
		kfree(up);
		return -ENOMEM;
	}
	up->path_len = rel_len;
	up->verdict = -1;
	kref_init(&up->refs);
	init_completion(&up->done);

	/* A bridge may have closed while resolving the path. */
	mutex_lock(&xetafs_upcall_lock);
	if (!xetafs_upcall_reader_open || sbinfo->mount_id == 0 ||
	    !xetafs_upcall_next_id) {
		mutex_unlock(&xetafs_upcall_lock);
		kref_put(&up->refs, xetafs_upcall_free);
		return 0;
	}
	up->id = xetafs_upcall_next_id++;
	up->generation = xetafs_upcall_generation;
	up->mount_id = sbinfo->mount_id;
	list_add_tail(&up->link, &xetafs_upcall_pending);
	mutex_unlock(&xetafs_upcall_lock);

	wake_up_interruptible(&xetafs_upcall_readq);

	/* Block for the verdict; the creator stays killable throughout. */
	wait = wait_for_completion_killable_timeout(
		&up->done, msecs_to_jiffies(XETAFS_LOCK_TIMEOUT_MS));

	mutex_lock(&xetafs_upcall_lock);
	if (up->verdict < 0) {
		/* A killed caller withdraws. A timed-out caller creates locally. */
		list_del(&up->link);
		err = wait == 0 ? 0 : -EINTR;
	} else {
		switch (up->verdict) {
		case XETAFS_VERDICT_OK:
			host_granted = true;
			fallthrough;
		case XETAFS_VERDICT_LOCAL:
			err = 0;
			break;
		case XETAFS_VERDICT_EXISTS:
			err = -EEXIST;
			break;
		default:
			err = -EIO;
			break;
		}
	}
	mutex_unlock(&xetafs_upcall_lock);

	if (host_granted)
		*granted = up;
	else
		kref_put(&up->refs, xetafs_upcall_free);
	return err;
}

/* Queue the lower result before a following create in its directory can run.
 * A replacement opener has no claim on the old link's grant.
 */
static void xetafs_report_create(struct xetafs_upcall *up, int error)
{
	mutex_lock(&xetafs_upcall_lock);
	if (xetafs_upcall_reader_open &&
	    up->generation == xetafs_upcall_generation) {
		up->reported = true;
		up->create_error = error;
		list_add_tail(&up->link, &xetafs_upcall_pending);
		mutex_unlock(&xetafs_upcall_lock);
		wake_up_interruptible(&xetafs_upcall_readq);
		return;
	}
	mutex_unlock(&xetafs_upcall_lock);
	kref_put(&up->refs, xetafs_upcall_free);
}

/* Enforces the single-reader rule for /dev/xetafs. */
static int xetafs_dev_open(struct inode *inode, struct file *file)
{
	int err = 0;

	if (!capable(CAP_SYS_ADMIN))
		return -EPERM;
	mutex_lock(&xetafs_upcall_lock);
	if (xetafs_upcall_reader_open)
		err = -EBUSY;
	else {
		xetafs_upcall_generation++;
		WRITE_ONCE(xetafs_upcall_reader_open, true);
	}
	mutex_unlock(&xetafs_upcall_lock);

	return err;
}

/* Release queued and delivered creators immediately to local service. */
static int xetafs_dev_release(struct inode *inode, struct file *file)
{
	struct xetafs_upcall *up, *tmp;

	mutex_lock(&xetafs_upcall_lock);
	WRITE_ONCE(xetafs_upcall_reader_open, false);
	list_for_each_entry_safe(up, tmp, &xetafs_upcall_pending, link) {
		list_del_init(&up->link);
		if (up->reported) {
			kref_put(&up->refs, xetafs_upcall_free);
			continue;
		}
		up->verdict = XETAFS_VERDICT_LOCAL;
		complete(&up->done);
	}
	list_for_each_entry_safe(up, tmp, &xetafs_upcall_inflight, link) {
		list_del_init(&up->link);
		up->verdict = XETAFS_VERDICT_LOCAL;
		complete(&up->done);
	}
	mutex_unlock(&xetafs_upcall_lock);

	return 0;
}

/*
 * Delivers the oldest pending request record to the daemon and moves it to
 * the in-flight queue. Blocks until a request is available unless the
 * device was opened O_NONBLOCK.
 */
static ssize_t xetafs_dev_read(struct file *file, char __user *ubuf,
				size_t count, loff_t *ppos)
{
	struct xetafs_upcall_request hdr = {};
	struct xetafs_upcall_outcome outcome = {};
	struct xetafs_upcall *up;
	size_t record_len;
	char *record;
	u64 id;
	int err;

	/*
	 * The record is staged into a kernel buffer under the lock: once the
	 * lock drops, a timed-out or killed creator may dequeue and free the
	 * upcall at any moment, so its memory must never be touched during
	 * the user copy.
	 */
	if (count < sizeof(hdr) + XETAFS_UPCALL_PATH_MAX)
		return -EINVAL;
	record = kmalloc(sizeof(hdr) + XETAFS_UPCALL_PATH_MAX, GFP_KERNEL);
	if (!record)
		return -ENOMEM;

	for (;;) {
		mutex_lock(&xetafs_upcall_lock);
		up = list_first_entry_or_null(&xetafs_upcall_pending,
					      struct xetafs_upcall, link);
		if (up)
			break;
		mutex_unlock(&xetafs_upcall_lock);

		if (file->f_flags & O_NONBLOCK) {
			kfree(record);
			return -EAGAIN;
		}

		err = wait_event_interruptible(
			xetafs_upcall_readq,
			!list_empty(&xetafs_upcall_pending));
		if (err) {
			kfree(record);
			return err;
		}
	}

	/* An outcome has no creator left; the read owns it until copied. */
	if (up->reported) {
		list_del_init(&up->link);
		outcome.header.type = XETAFS_RECORD_OUTCOME;
		outcome.header.id = up->id;
		outcome.header.mount_id = up->mount_id;
		outcome.error = up->create_error;
		mutex_unlock(&xetafs_upcall_lock);
		kfree(record);
		if (copy_to_user(ubuf, &outcome, sizeof(outcome))) {
			mutex_lock(&xetafs_upcall_lock);
			list_add(&up->link, &xetafs_upcall_pending);
			mutex_unlock(&xetafs_upcall_lock);
			wake_up_interruptible(&xetafs_upcall_readq);
			return -EFAULT;
		}
		kref_put(&up->refs, xetafs_upcall_free);
		return sizeof(outcome);
	}

	record_len = sizeof(hdr) + up->path_len;
	hdr.header.type = XETAFS_RECORD_REQUEST;
	hdr.header.id = up->id;
	hdr.header.mount_id = up->mount_id;
	hdr.path_len = up->path_len;
	memcpy(record, &hdr, sizeof(hdr));
	memcpy(record + sizeof(hdr), up->path, up->path_len);
	id = up->id;

	/* Hand the request to the daemon before the user copy. */
	list_move_tail(&up->link, &xetafs_upcall_inflight);
	mutex_unlock(&xetafs_upcall_lock);

	if (copy_to_user(ubuf, record, record_len)) {
		/*
		 * Re-queue by id so the request is not lost on a bad buffer.
		 * The lookup tolerates the creator having dequeued itself in
		 * the meantime.
		 */
		mutex_lock(&xetafs_upcall_lock);
		list_for_each_entry(up, &xetafs_upcall_inflight, link) {
			if (up->id == id) {
				list_move(&up->link, &xetafs_upcall_pending);
				break;
			}
		}
		mutex_unlock(&xetafs_upcall_lock);
		kfree(record);
		return -EFAULT;
	}

	kfree(record);
	return record_len;
}

/*
 * Delivers a verdict without waiting for the lower create. Its result is
 * a separate OUTCOME on the read queue.
 */
static ssize_t xetafs_dev_write(struct file *file, const char __user *ubuf,
				 size_t count, loff_t *ppos)
{
	struct xetafs_upcall_verdict rec;
	struct xetafs_upcall *up;
	bool found = false;

	if (count != sizeof(rec))
		return -EINVAL;
	if (copy_from_user(&rec, ubuf, sizeof(rec)))
		return -EFAULT;
	if (rec.verdict > XETAFS_VERDICT_LOCAL)
		return -EINVAL;

	mutex_lock(&xetafs_upcall_lock);
	list_for_each_entry(up, &xetafs_upcall_inflight, link) {
		if (up->id == rec.id) {
			list_del_init(&up->link);
			up->verdict = rec.verdict;
			complete(&up->done);
			found = true;
			break;
		}
	}
	mutex_unlock(&xetafs_upcall_lock);

	/* A late grant cannot claim a creator that already withdrew. */
	return found ? (ssize_t)sizeof(rec) : -ESRCH;
}

/*
 * XETAFS_IOC_REGISTER: binds the xetafs mount whose root-directory fd is
 * passed by value and returns the assigned mount id. The daemon calls this
 * once per mount it performs and owns the mount_id ⇄ share mapping. A mount
 * qualifies when it arbitrates exclusive creates through lockpaths.
 */
static long xetafs_dev_ioctl(struct file *file, unsigned int cmd,
			      unsigned long arg)
{
	struct xetafs_super_info *sbinfo;
	struct fd f;
	long ret;

	if (cmd == XETAFS_IOC_ABI)
		return XETAFS_DEVICE_ABI;
	if (cmd != XETAFS_IOC_REGISTER)
		return -ENOTTY;

	f = fdget(arg);
	if (!fd_file(f))
		return -EBADF;

	if (fd_file(f)->f_path.dentry->d_sb->s_type != &xetafs_type) {
		fdput(f);
		return -EINVAL;
	}

	sbinfo = fd_file(f)->f_path.dentry->d_sb->s_fs_info;
	if (!sbinfo->locks || !d_is_dir(fd_file(f)->f_path.dentry)) {
		fdput(f);
		return -EINVAL;
	}

	/* Registration binds this mount to arbitration for its lifetime. */
	mutex_lock(&xetafs_upcall_lock);
	if (sbinfo->mount_id == 0)
		WRITE_ONCE(sbinfo->mount_id, xetafs_next_mount_id++);
	ret = sbinfo->mount_id;
	mutex_unlock(&xetafs_upcall_lock);

	fdput(f);
	return ret;
}

/* Both requests and completed creates wake the bridge's event loop. */
static __poll_t xetafs_dev_poll(struct file *file, poll_table *wait)
{
	__poll_t events = 0;

	poll_wait(file, &xetafs_upcall_readq, wait);
	mutex_lock(&xetafs_upcall_lock);
	if (!list_empty(&xetafs_upcall_pending))
		events = EPOLLIN | EPOLLRDNORM;
	mutex_unlock(&xetafs_upcall_lock);
	return events;
}

static const struct file_operations xetafs_dev_fops = {
	.owner = THIS_MODULE,
	.open = xetafs_dev_open,
	.release = xetafs_dev_release,
	.read = xetafs_dev_read,
	.poll = xetafs_dev_poll,
	.write = xetafs_dev_write,
	.unlocked_ioctl = xetafs_dev_ioctl,
	.llseek = noop_llseek,
};

static struct miscdevice xetafs_dev = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "xetafs",
	.fops = &xetafs_dev_fops,
};

static void xetafs_d_release(struct dentry *dentry)
{
	struct dentry *lowerd = dentry->d_fsdata;

	if (lowerd)
		dput(lowerd);
}

static struct dentry *xetafs_d_real(struct dentry *dentry,
				     enum d_real_type type)
{
	struct dentry *lowerd = dentry->d_fsdata;

	/* Data and metadata both live on the lower dentry. */
	return d_real(lowerd, type);
}

/* A lower root is normally unhashed. A non-root dentry removed or replaced
 * on the host requires a fresh lookup. The upper inode pins its lower inode.
 */
static bool xetafs_dentry_current(struct dentry *upper, struct dentry *lower)
{
	struct inode *inode = d_inode(upper);

	return (!d_unhashed(lower) || IS_ROOT(lower)) &&
	       d_inode(lower) == (inode ? inode->i_private : NULL);
}

/* A mount or magic-link jump already selected this object, not its old
 * name. The held lower dentry remains usable after unlink or replacement;
 * only the lower filesystem's weak revalidation can reject that object.
 */
static int xetafs_d_weak_revalidate(struct dentry *dentry, unsigned int flags)
{
	struct dentry *lower = dentry->d_fsdata;
	struct inode *inode = d_inode(dentry);
	int valid = 1;

	if (flags & LOOKUP_RCU)
		return lower->d_flags & DCACHE_OP_WEAK_REVALIDATE ? -ECHILD : 1;
	if (lower->d_flags & DCACHE_OP_WEAK_REVALIDATE)
		valid = lower->d_op->d_weak_revalidate(lower, flags);
	if (valid > 0 && inode)
		xetafs_copyattr(inode->i_private, inode);
	return valid;
}

static int xetafs_d_revalidate(struct inode *dir, const struct qstr *name,
			       struct dentry *dentry, unsigned int flags)
{
	struct dentry *lower = dentry->d_fsdata;
	struct inode *inode = d_inode(dentry);
	int valid = 1;

	if (!xetafs_dentry_current(dentry, lower))
		return 0;
	if (flags & LOOKUP_RCU)
		return lower->d_flags & DCACHE_OP_REVALIDATE ? -ECHILD : 1;

	if (lower->d_flags & DCACHE_OP_REVALIDATE) {
		valid = lower->d_op->d_revalidate(dir->i_private, name, lower, flags);
		/* We called the lower revalidator directly. Retire its rejected
		 * dentry as a lower VFS lookup would, so the new upper lookup
		 * cannot pick up the stale positive name a second time.
		 */
		if (!valid)
			d_invalidate(lower);
	}
	if (valid > 0 && inode)
		xetafs_copyattr(inode->i_private, inode);
	return valid;
}

static const struct dentry_operations xetafs_dentry_ops = {
	.d_release	   = xetafs_d_release,
	.d_real		   = xetafs_d_real,
	.d_revalidate	   = xetafs_d_revalidate,
	.d_weak_revalidate = xetafs_d_weak_revalidate,
};

static const char *xetafs_get_link(struct dentry *dentry, struct inode *inode,
				    struct delayed_call *done)
{
	const char *p;
	const struct cred *oldcred;
	struct dentry *lowerd;

	/* RCU lookup not supported */
	if (!dentry)
		return ERR_PTR(-ECHILD);

	lowerd = dentry->d_fsdata;
	oldcred = xetafs_override_creds(dentry->d_sb);
	p = vfs_get_link(lowerd, done);
	revert_creds(oldcred);

	return p;
}

static int xetafs_dynamic_permission(struct inode *inode, int mask);

static int xetafs_xattr_get(const struct xattr_handler *handler,
			     struct dentry *dentry, struct inode *inode,
			     const char *name, void *value, size_t size)
{
	struct dentry *lowerd = dentry->d_fsdata;
	int err;
	const struct cred *oldcred;

	oldcred = xetafs_override_creds(dentry->d_sb);
	err = vfs_getxattr(&nop_mnt_idmap, lowerd, name, value, size);
	revert_creds(oldcred);

	return err;
}

static ssize_t xetafs_listxattr(struct dentry *dentry, char *list,
				 size_t size)
{
	struct dentry *lowerd = dentry->d_fsdata;
	int err;
	const struct cred *oldcred;

	oldcred = xetafs_override_creds(dentry->d_sb);
	err = vfs_listxattr(lowerd, list, size);
	revert_creds(oldcred);

	return err;
}

/* A mutation pins write access on the lower mount for the entire lower call. */
static int xetafs_xattr_set(const struct xattr_handler *handler,
			    struct mnt_idmap *idmap, struct dentry *dentry,
			    struct inode *inode, const char *name,
			    const void *value, size_t size, int flags)
{
	struct xetafs_super_info *info = inode->i_sb->s_fs_info;
	struct dentry *lower = dentry->d_fsdata;
	const struct cred *oldcred;
	int err;

	if (info->own == XETAFS_OWN_DYNAMIC) {
		err = xetafs_dynamic_permission(inode, MAY_WRITE);
		if (err)
			return err;
	}
	err = mnt_want_write(info->mnt);
	if (err)
		return err;

	oldcred = override_creds(info->creator_cred);
	if (value)
		err = vfs_setxattr(&nop_mnt_idmap, lower, name, value, size, flags);
	else
		err = vfs_removexattr(&nop_mnt_idmap, lower, name);
	revert_creds(oldcred);
	xetafs_copyattr(d_inode(lower), inode);
	mnt_drop_write(info->mnt);
	return err;
}

static int xetafs_inode_test(struct inode *inode, void *data)
{
	return inode->i_private == data;
}

static int xetafs_inode_set(struct inode *inode, void *data)
{
	inode->i_private = data;
	return 0;
}

/* All upper names use the same inode cache, including creates and hard links. */
static struct inode *xetafs_get_inode(struct super_block *sb, struct dentry *lower)
{
	struct inode *object = d_inode(lower);
	struct inode *inode;

	inode = iget5_locked(sb, (unsigned long)object, xetafs_inode_test,
			     xetafs_inode_set, object);
	if (inode && (inode_state_read_once(inode) & I_NEW)) {
		ihold(object);
		xetafs_fill_inode(inode, object->i_ino, object->i_mode, 0, lower);
		unlock_new_inode(inode);
	}
	return inode;
}

/* The caller holds the lower parent's directory lock across this test. */
static bool xetafs_lower_child(struct dentry *parent, struct dentry *child)
{
	return !d_unhashed(child) && child->d_parent == parent;
}

/*
 * Creates a regular file through a lower filesystem's atomic-open path.
 *
 * Use the lower filesystem's own namei path for regular-file creation.
 * The exclusive flag is passed through to reject an existing name.
 *
 * The caller must not hold loweri_dir's inode lock: namei owns that locking.
 * Nor may it hold write access to the lower mount: namei takes that itself
 * for an O_CREAT open (open_last_lookups calls mnt_want_write), and a second,
 * nested hold of the lower superblock's sb_writers can deadlock against a
 * freeze queued between the two. The caller has already installed the
 * canonical object credentials, and still holds the upper parent lock,
 * preserving xetafs's upper serialization. Transfer the returned file's
 * actual lower dentry into the upper dentry before returning.
 */
static int xetafs_atomic_lower_create(struct dentry *dentry,
				       struct dentry **lowerd_new,
				       umode_t mode, bool excl)
{
	struct xetafs_super_info *sbinfo = dentry->d_sb->s_fs_info;
	struct path lower_parent = {
		.mnt = sbinfo->mnt,
		.dentry = dentry->d_parent->d_fsdata,
	};
	struct dentry *opened_lowerd;
	struct file *lower_file;
	int flags = O_CREAT | O_NOFOLLOW | O_WRONLY;

	if (excl)
		flags |= O_EXCL;

	lower_file = file_open_root(&lower_parent, dentry->d_name.name,
				    flags, mode);
	if (IS_ERR(lower_file))
		return PTR_ERR(lower_file);

	opened_lowerd = dget(lower_file->f_path.dentry);
	fput(lower_file);

	if (WARN_ON(!d_inode(opened_lowerd))) {
		dput(opened_lowerd);
		return -EIO;
	}

	if (opened_lowerd != *lowerd_new) {
		dput(*lowerd_new);
		*lowerd_new = opened_lowerd;
		dentry->d_fsdata = opened_lowerd;
	} else {
		dput(opened_lowerd);
	}

	return 0;
}

/*
 * Creates one lower object for an upper create, mkdir, symlink, mknod or
 * link, and instantiates the upper dentry with the object's upper inode.
 *
 * Every lower mutation runs with write access to the lower mount. The VFS
 * helpers (vfs_create, vfs_mkdir and the rest) expect the caller to hold it,
 * so this function takes it around them. The atomic-open path instead
 * reaches the lower filesystem through file_open_root, whose namei takes
 * write access itself, so this function must not hold it there as well.
 */
static int xetafs_create_object(struct inode *diri, struct dentry *dentry,
				 umode_t mode, const char *symlink,
				 struct dentry *hardlink, bool excl)
{
	struct xetafs_super_info *info = diri->i_sb->s_fs_info;
	struct dentry *parent = dentry->d_parent->d_fsdata;
	struct dentry *lower = dentry->d_fsdata;
	struct inode *dir = d_inode(parent), *inode;
	const struct cred *oldcred;
	bool atomic = !hardlink && S_ISREG(mode) && dir->i_op->atomic_open;
	int err;

	/* Hold write access for the VFS helpers only; see above. A read-only
	 * lower mount fails the atomic path with EROFS from its own namei.
	 */
	if (!atomic) {
		err = mnt_want_write(info->mnt);
		if (err)
			return err;
	}
	inode_lock_nested(dir, I_MUTEX_PARENT);
	if (!xetafs_lower_child(parent, lower)) {
		d_drop(dentry);
		err = -ESTALE;
		goto unlock;
	}

	/* Atomic open resolves the upper name anew under the pinned parent.
	 * Its lower namei path takes its own directory lock.
	 */
	oldcred = override_creds(hardlink ? info->creator_cred : info->storage_cred);
	if (atomic) {
		inode_unlock(dir);
		err = xetafs_atomic_lower_create(dentry, &lower, mode, excl);
		inode_lock_nested(dir, I_MUTEX_PARENT);
	} else if (hardlink) {
		err = vfs_link(hardlink->d_fsdata, &nop_mnt_idmap, dir, lower, NULL);
	} else if (S_ISDIR(mode)) {
		/* The helper consumes the extra dentry reference on failure. */
		struct dentry *created = vfs_mkdir(&nop_mnt_idmap, dir,
						 dget(lower), mode, NULL);

		err = PTR_ERR_OR_ZERO(created);
		if (err) {
			/* Linux 7.3 also unlocked the lower parent on this path. */
			revert_creds(oldcred);
			goto drop_write;
		}
		dentry->d_fsdata = created;
		dput(lower);
		lower = created;
	} else if (S_ISREG(mode)) {
		err = vfs_create(&nop_mnt_idmap, lower, mode, NULL);
	} else if (S_ISLNK(mode)) {
		err = vfs_symlink(&nop_mnt_idmap, dir, lower, symlink, NULL);
	} else {
		err = vfs_mknod(&nop_mnt_idmap, dir, lower, mode, 0, NULL);
	}
	revert_creds(oldcred);
	if (err)
		goto unlock;

	/* The lower create may have raced another upper lookup. Reuse the
	 * existing inode so every mount and hard link sees the same object.
	 */
	inode = xetafs_get_inode(diri->i_sb, lower);
	if (!inode) {
		d_drop(dentry);
		err = -ENOMEM;
		goto unlock;
	}
	xetafs_copyattr(d_inode(lower), inode);
	d_instantiate(dentry, inode);
	xetafs_copyattr(dir, diri);
unlock:
	inode_unlock(dir);
drop_write:
	if (!atomic)
		mnt_drop_write(info->mnt);
	return err;
}

/* Complete a broker grant with the result of the actual lower create. */
static int xetafs_do_create(struct inode *dir, struct dentry *dentry,
			    umode_t mode, bool excl)
{
	struct xetafs_super_info *sbinfo = dir->i_sb->s_fs_info;
	struct xetafs_upcall *granted = NULL;
	int err;

	mode |= S_IFREG;

	/* Ordinary temporary files and mounts without lock patterns stay local. */
	if (excl && xetafs_lock_matches(sbinfo->locks, &dentry->d_name)) {
		err = xetafs_oexcl_upcall(sbinfo, dentry, &granted);

		if (err)
			return err;
	}

	/* The host lock is final only if the actual guest create succeeds. */
	err = xetafs_create_object(dir, dentry, mode, NULL, NULL, excl);
	if (granted)
		xetafs_report_create(granted, err);
	return err;
}

/* Non-open VFS creates require a new name; open flags use atomic_open. */
static int xetafs_create(struct mnt_idmap *idmap, struct inode *dir,
			 struct dentry *dentry, umode_t mode)
{
	return xetafs_do_create(dir, dentry, mode, true);
}

/* Instantiates the supplied upper dentry; no alternate upper is returned. */
static struct dentry *xetafs_mkdir(struct mnt_idmap *idmap, struct inode *dir,
				  struct dentry *dentry, umode_t mode)
{
	int err;

	mode |= S_IFDIR;

	err = xetafs_create_object(dir, dentry, mode, NULL, NULL, false);
	return ERR_PTR(err);
}

static int xetafs_link(struct dentry *hardlink, struct inode *dir,
			struct dentry *dentry)
{
	return xetafs_create_object(dir, dentry, 0, NULL, hardlink, false);
}

static int xetafs_mknod(struct mnt_idmap *idmap,
			 struct inode *dir, struct dentry *dentry, umode_t mode,
			 dev_t rdev)
{
	if (!S_ISFIFO(mode) && !S_ISSOCK(mode))
		return -EPERM;

	return xetafs_create_object(dir, dentry, mode, NULL, NULL, false);
}

static int xetafs_symlink(struct mnt_idmap *idmap, struct inode *dir, struct dentry *dentry,
			   const char *symlink)
{
	return xetafs_create_object(dir, dentry, S_IFLNK, symlink, NULL, false);
}

static int xetafs_rm(struct inode *dir, struct dentry *dentry, bool rmdir)
{
	struct dentry *lowerd = dentry->d_fsdata;
	struct inode *loweri = dir->i_private;
	struct inode *inode = d_inode(dentry);
	int err;
	const struct cred *oldcred;

	struct xetafs_super_info *info = dir->i_sb->s_fs_info;

	err = mnt_want_write(info->mnt);
	if (err)
		return err;
	inode_lock_nested(loweri, I_MUTEX_PARENT);
	if (!xetafs_lower_child(dentry->d_parent->d_fsdata, lowerd)) {
		err = -ESTALE;
		d_drop(dentry);
		goto unlock;
	}

	/* Pin the lower victim across the call, as ecryptfs does. The upper
	 * dentry's reference may be its only one, and on success the VFS
	 * d_delete()s it, which turns a dentry nobody else holds negative in
	 * place. A process that resolved the upper dentry before this unlink,
	 * such as a concurrent stat, still holds it positive and would then
	 * reach a lower dentry without an inode. Held here, the lower dentry
	 * is only unhashed and keeps its inode until the upper one is released.
	 */
	dget(lowerd);
	oldcred = override_creds(info->creator_cred);
	if (rmdir)
		err = vfs_rmdir(&nop_mnt_idmap, loweri, lowerd, NULL);
	else
		err = vfs_unlink(&nop_mnt_idmap, loweri, lowerd, NULL);
	revert_creds(oldcred);
	dput(lowerd);
	if (!err) {
		d_drop(dentry);
		xetafs_copyattr(inode->i_private, inode);
		xetafs_copyattr(loweri, dir);
	}
unlock:
	inode_unlock(loweri);
	mnt_drop_write(info->mnt);
	return err;
}

static int xetafs_unlink(struct inode *dir, struct dentry *dentry)
{
	return xetafs_rm(dir, dentry, false);
}

static int xetafs_rmdir(struct inode *dir, struct dentry *dentry)
{
	return xetafs_rm(dir, dentry, true);
}

static int xetafs_rename(struct mnt_idmap *idmap,
			  struct inode *olddir, struct dentry *old,
			  struct inode *newdir, struct dentry *new,
			  unsigned int flags)
{
	struct dentry *lowerd_dir_old = old->d_parent->d_fsdata,
		      *lowerd_dir_new = new->d_parent->d_fsdata,
		      *lowerd_old = old->d_fsdata, *lowerd_new = new->d_fsdata;
	struct inode *loweri_dir_old = lowerd_dir_old->d_inode,
		     *loweri_dir_new = lowerd_dir_new->d_inode;
	struct xetafs_super_info *sbinfo = old->d_sb->s_fs_info;
	struct renamedata rd = {
		.mnt_idmap	= &nop_mnt_idmap,
		.old_parent	= lowerd_dir_old,
		.old_dentry	= lowerd_old,
		.new_parent	= lowerd_dir_new,
		.new_dentry	= lowerd_new,
		.flags		= flags,
	};
	int err = -EINVAL;
	const struct cred *oldcred;

	if (flags & ~(RENAME_NOREPLACE | RENAME_EXCHANGE))
		return -EINVAL;

	/* Each directory that changes parent needs its presented write bit. */
	if (olddir != newdir && sbinfo->own == XETAFS_OWN_DYNAMIC) {
		if (d_is_dir(old) &&
		    (err = xetafs_dynamic_permission(d_inode(old), MAY_WRITE)))
			return err;
		if ((flags & RENAME_EXCHANGE) && d_is_dir(new) &&
		    (err = xetafs_dynamic_permission(d_inode(new), MAY_WRITE)))
			return err;
	}

	err = mnt_want_write(sbinfo->mnt);
	if (err)
		return err;
	/* The stock helper pins the names and validates their locked parents. */
	err = start_renaming_two_dentries(&rd, lowerd_old, lowerd_new);
	if (err) {
		/* Upper namei checked ancestry. A changed lower namespace needs
		 * a fresh upper lookup before retrying the operation.
		 */
		if (err == -EINVAL) {
			d_drop(old);
			d_drop(new);
			err = -ESTALE;
		}
		goto out_drop_write;
	}
	if (!xetafs_lower_child(lowerd_dir_old, lowerd_old) ||
	    !xetafs_lower_child(lowerd_dir_new, lowerd_new) ||
	    ((flags & RENAME_EXCHANGE) && !d_is_positive(lowerd_new))) {
		d_drop(old);
		d_drop(new);
		err = -ESTALE;
		goto out_unlock;
	}

	oldcred = xetafs_override_creds(old->d_sb);
	err = vfs_rename(&rd);
	revert_creds(oldcred);

	xetafs_copyattr(loweri_dir_old, olddir);
	xetafs_copyattr(loweri_dir_new, newdir);

out_unlock:
	end_renaming(&rd);
out_drop_write:
	mnt_drop_write(sbinfo->mnt);

	return err;
}

static struct dentry *xetafs_lookup(struct inode *dir, struct dentry *dentry,
				     unsigned int flags)
{
	struct dentry *new;
	const struct cred *oldcred;
	struct dentry *lowerd = dentry->d_parent->d_fsdata;
	struct inode *inode = NULL;
	struct qstr name = dentry->d_name;

	oldcred = xetafs_override_creds(dentry->d_sb);
	new = lookup_one_unlocked(&nop_mnt_idmap, &name, lowerd);
	revert_creds(oldcred);
	if (IS_ERR(new))
		return new;

	if (d_is_positive(new)) {
		inode = xetafs_get_inode(dentry->d_sb, new);
		if (!inode) {
			dput(new);
			return ERR_PTR(-ENOMEM);
		}
	}
	dentry->d_fsdata = new;
	return d_splice_alias(inode, dentry);
}

/*
 * Linux 7.3 no longer passes O_EXCL to ->create. Keep the distinction for
 * lock arbitration here, then let the VFS perform the ordinary upper open.
 * No lower descriptor or special creator access survives this callback.
 */
static int xetafs_atomic_open(struct inode *dir, struct dentry *entry,
			      struct file *file, unsigned int flags, umode_t mode)
{
	int err;

	/* Resolve an unfinished lookup before deciding whether to create. */
	if (d_in_lookup(entry)) {
		struct dentry *res = xetafs_lookup(dir, entry, 0);

		if (res || d_really_is_positive(entry))
			return finish_no_open(file, res);
	}
	if (!(flags & O_CREAT))
		return finish_no_open(file, NULL);

	/* Only an exclusive open consults the broker for a matching name. */
	err = xetafs_do_create(dir, entry, mode, flags & O_EXCL);
	if (err)
		return err;
	file->f_mode |= FMODE_CREATED;
	return finish_no_open(file, NULL);
}

/*
 * For dynamic ownership checks the calling task
 * is always treated as the object's owner, so the owner rwx class governs
 * every caller. The capability escapes mirror generic_permission's
 * acl_permission_check fallbacks so root-like tasks keep their usual
 * overrides.
 */
static int xetafs_dynamic_permission(struct inode *inode, int mask)
{
	umode_t mode = inode->i_mode;
	int requested = mask & (MAY_READ | MAY_WRITE | MAY_EXEC);
	int granted = (mode >> 6) & 7;

	/* MAY_READ/WRITE/EXEC coincide with the rwx bit values. */
	if ((requested & ~granted) == 0)
		return 0;

	/* Mirror generic_permission's capability fallbacks for directories. */
	if (S_ISDIR(mode)) {
		if (!(mask & MAY_WRITE) &&
		    capable_wrt_inode_uidgid(&nop_mnt_idmap, inode,
					     CAP_DAC_READ_SEARCH))
			return 0;
		if (capable_wrt_inode_uidgid(&nop_mnt_idmap, inode,
					     CAP_DAC_OVERRIDE))
			return 0;
		return -EACCES;
	}

	/*
	 * CAP_DAC_OVERRIDE never grants execute on a file with no execute
	 * bits at all, matching the generic rule.
	 */
	if (!(mask & MAY_EXEC) || (mode & S_IXUGO))
		if (capable_wrt_inode_uidgid(&nop_mnt_idmap, inode,
					     CAP_DAC_OVERRIDE))
			return 0;

	if (requested == MAY_READ &&
	    capable_wrt_inode_uidgid(&nop_mnt_idmap, inode,
				     CAP_DAC_READ_SEARCH))
		return 0;

	return -EACCES;
}

static int xetafs_permission(struct mnt_idmap *idmap, struct inode *inode, int mask)
{
	int err;
	const struct cred *oldcred;
	struct inode *loweri = inode->i_private;
	struct xetafs_super_info *sbinfo = inode->i_sb->s_fs_info;

	if (!loweri) {
		WARN_ON(!(mask & MAY_NOT_BLOCK));
		return -ECHILD;
	}

	/*
	 * Dynamic mode replaces the generic owner/group/other resolution
	 * with the caller-is-owner rule; the backing-store check below still
	 * runs with the mounter's creds as defense in depth.
	 */
	/*
	 * may_setattr() represents an ordinary UTIME_NOW update as a bare
	 * MAY_WRITE permission query when the cached inode's canonical owner
	 * differs from the dynamic caller. Admit only that ambiguous bare
	 * query here. Calls carrying MAY_OPEN or MAY_ACCESS still use the
	 * presented owner's mode bits, while truncate and cross-directory
	 * directory rename recheck those bits in their operation callbacks.
	 */
	if (sbinfo->own == XETAFS_OWN_DYNAMIC && mask == MAY_WRITE)
		err = 0;
	else if (sbinfo->own == XETAFS_OWN_DYNAMIC)
		err = xetafs_dynamic_permission(inode, mask);
	else
		err = generic_permission(&nop_mnt_idmap, inode, mask);
	if (err)
		return err;

	oldcred = xetafs_override_creds(inode->i_sb);
	err = inode_permission(&nop_mnt_idmap, loweri, mask);
	revert_creds(oldcred);

	return err;
}

/*
 * Applies setattr_prepare's ordinary owner checks through dynamic ownership's
 * caller-is-owner presentation. Only the temporary upper-layer authorization
 * view changes; the lower notify_change still runs with the mount creator's
 * credentials and preserves the canonical backing owner.
 */
static int xetafs_dynamic_setattr_prepare(struct dentry *dentry,
					    struct iattr *attr)
{
	struct inode *inode = d_inode(dentry);
	struct cred *projected;
	const struct cred *oldcred;
	int err;

	projected = prepare_creds();
	if (!projected)
		return -ENOMEM;

	projected->fsuid = inode->i_uid;
	projected->fsgid = inode->i_gid;
	oldcred = override_creds(projected);
	err = setattr_prepare(&nop_mnt_idmap, dentry, attr);
	revert_creds(oldcred);
	put_cred(projected);

	return err;
}

static int xetafs_setattr(struct mnt_idmap *idmap, struct dentry *dentry, struct iattr *attr)
{
	struct dentry *lowerd = dentry->d_fsdata;
	struct inode *loweri = lowerd->d_inode;
	struct iattr newattr;
	const struct cred *oldcred;
	struct super_block *sb = dentry->d_sb;
	struct xetafs_super_info *sbinfo = sb->s_fs_info;
	int err;

	/*
	 * Dynamic mode accepts and ignores chown and chgrp requests.
	 * The ownership request is
	 * stripped before setattr_prepare so a plain chown from any caller
	 * succeeds without touching the backing store. If nothing actionable
	 * remains the call returns success outright.
	 */
	if (sbinfo->own == XETAFS_OWN_DYNAMIC &&
	    (attr->ia_valid & (ATTR_UID | ATTR_GID))) {
		attr->ia_valid &= ~(ATTR_UID | ATTR_GID);
		if (!(attr->ia_valid &
		      (ATTR_MODE | ATTR_SIZE | ATTR_ATIME | ATTR_MTIME |
		       ATTR_ATIME_SET | ATTR_MTIME_SET | ATTR_KILL_SUID |
		       ATTR_KILL_SGID)))
			return 0;
	}

	/*
	 * A path-based truncate reaches this callback after the same bare
	 * MAY_WRITE query used by ATTR_TOUCH. Reapply the presented owner's
	 * write bit before changing file contents so admitting touch does not
	 * make a read-only file truncatable.
	 */
	if (sbinfo->own == XETAFS_OWN_DYNAMIC &&
	    (attr->ia_valid & ATTR_SIZE) && !(attr->ia_valid & ATTR_FILE)) {
		err = xetafs_dynamic_permission(d_inode(dentry), MAY_WRITE);
		if (err)
			return err;
	}

	if (sbinfo->own == XETAFS_OWN_DYNAMIC)
		err = xetafs_dynamic_setattr_prepare(dentry, attr);
	else
		err = setattr_prepare(&nop_mnt_idmap, dentry, attr);
	if (err)
		return err;

	newattr = *attr;
	/* Both presentations acknowledge permitted ownership changes locally. */
	newattr.ia_valid &= ~(ATTR_UID | ATTR_GID);
	if (!(newattr.ia_valid & (ATTR_MODE | ATTR_SIZE | ATTR_ATIME | ATTR_MTIME |
				  ATTR_KILL_SUID | ATTR_KILL_SGID)))
		return 0;
	if ((newattr.ia_valid & ATTR_FILE) && newattr.ia_file)
		newattr.ia_file = newattr.ia_file->private_data;

	/*
	 * mode change is for clearing setuid/setgid bits. Allow lower fs
	 * to interpret this in its own way.
	 */
	if (newattr.ia_valid & (ATTR_KILL_SUID|ATTR_KILL_SGID))
		newattr.ia_valid &= ~ATTR_MODE;

	err = mnt_want_write(sbinfo->mnt);
	if (err)
		return err;
	inode_lock(loweri);
	oldcred = xetafs_override_creds(dentry->d_sb);
	err = notify_change(&nop_mnt_idmap, lowerd, &newattr, NULL);
	revert_creds(oldcred);
	inode_unlock(loweri);
	mnt_drop_write(sbinfo->mnt);

	xetafs_copyattr(loweri, d_inode(dentry));

	return err;
}

static int xetafs_getattr(struct mnt_idmap *idmap,
			   const struct path *path, struct kstat *stat,
			   u32 request_mask, unsigned int query_flags)
{
	struct inode *inode = path->dentry->d_inode;
	struct dentry *lowerd = path->dentry->d_fsdata;
	struct xetafs_super_info *info = path->dentry->d_sb->s_fs_info;
	struct path newpath = { .mnt = info->mnt, .dentry = lowerd };
	const struct cred *oldcred;
	int err;

	/*
	 * The VFS already checked the upper path's security hook. Query the
	 * lower path under the mount credentials, as other stacking filesystems
	 * do, without performing a second user-path security check.
	 */
	oldcred = xetafs_override_creds(inode->i_sb);
	err = vfs_getattr_nosec(&newpath, stat, request_mask, query_flags);
	revert_creds(oldcred);

	if (err)
		return err;

	switch (info->own) {
	case XETAFS_OWN_FIXED:
		stat->uid = info->fixed_kuid;
		stat->gid = info->fixed_kgid;
		break;
	case XETAFS_OWN_DYNAMIC:
		stat->uid = current_fsuid();
		stat->gid = current_fsgid();
		break;
	}

	return 0;
}

static const struct inode_operations xetafs_dir_inode_operations = {
	.lookup		= xetafs_lookup,
	.atomic_open	= xetafs_atomic_open,
	.mkdir		= xetafs_mkdir,
	.symlink	= xetafs_symlink,
	.unlink		= xetafs_unlink,
	.rmdir		= xetafs_rmdir,
	.rename		= xetafs_rename,
	.link		= xetafs_link,
	.setattr	= xetafs_setattr,
	.create		= xetafs_create,
	.mknod		= xetafs_mknod,
	.permission	= xetafs_permission,
	.getattr	= xetafs_getattr,
	.listxattr	= xetafs_listxattr,
};

static const struct inode_operations xetafs_file_inode_operations = {
	.getattr	= xetafs_getattr,
	.listxattr	= xetafs_listxattr,
	.permission	= xetafs_permission,
	.setattr	= xetafs_setattr,
};

static const struct inode_operations xetafs_special_inode_operations = {
	.getattr	= xetafs_getattr,
	.listxattr	= xetafs_listxattr,
	.permission	= xetafs_permission,
	.setattr	= xetafs_setattr,
};

static const struct inode_operations xetafs_symlink_inode_operations = {
	.getattr	= xetafs_getattr,
	.get_link	= xetafs_get_link,
	.listxattr	= xetafs_listxattr,
	.setattr	= xetafs_setattr,
};

#define XETAFS_SETFL_MASK (O_APPEND | O_NONBLOCK | O_NDELAY | O_DIRECT)

static int xetafs_change_flags(struct file *file, unsigned int flags)
{
	struct inode *inode = file_inode(file);
	int err;

	flags &= XETAFS_SETFL_MASK;

	if (((flags ^ file->f_flags) & O_APPEND) && IS_APPEND(inode))
		return -EPERM;

	if ((flags & O_DIRECT) && !(file->f_mode & FMODE_CAN_ODIRECT))
		return -EINVAL;

	if (file->f_op->check_flags) {
		err = file->f_op->check_flags(flags);
		if (err)
			return err;
	}

	spin_lock(&file->f_lock);
	file->f_flags = (file->f_flags & ~XETAFS_SETFL_MASK) | flags;
	file->f_iocb_flags = iocb_flags(file);
	spin_unlock(&file->f_lock);

	return 0;
}

static int xetafs_open(struct inode *inode, struct file *file)
{
	struct xetafs_super_info *info = inode->i_sb->s_fs_info;
	struct path lower = { .mnt = info->mnt, .dentry = file->f_path.dentry->d_fsdata };
	struct file *realfile;

	realfile = backing_file_open(file, file->f_flags, &lower, info->creator_cred);
	if (IS_ERR(realfile))
		return PTR_ERR(realfile);
	file->private_data = realfile;
	file->f_mapping = realfile->f_mapping;
	file->f_mode |= realfile->f_mode & FMODE_CAN_ODIRECT;

	return 0;
}

static int xetafs_dir_open(struct inode *inode, struct file *file)
{
	struct file *realfile;
	const struct cred *oldcred;
	struct dentry *lowerd = file->f_path.dentry->d_fsdata;
	struct xetafs_super_info *info = inode->i_sb->s_fs_info;
	struct path realpath = { .mnt = info->mnt, .dentry = lowerd };

	oldcred = xetafs_override_creds(file->f_path.dentry->d_sb);
	realfile = dentry_open(&realpath, file->f_flags | O_NOATIME,
			       info->creator_cred);
	revert_creds(oldcred);
	if (IS_ERR(realfile))
		return PTR_ERR(realfile);

	file->private_data = realfile;

	return 0;
}

static int xetafs_release(struct inode *inode, struct file *file)
{
	struct file *realfile = file->private_data;

	if (realfile)
		fput(realfile);

	return 0;
}

static int xetafs_dir_release(struct inode *inode, struct file *file)
{
	return xetafs_release(inode, file);
}

static loff_t xetafs_dir_llseek(struct file *file, loff_t offset, int whence)
{
	struct file *realfile = file->private_data;

	return vfs_llseek(realfile, offset, whence);
}

static loff_t xetafs_file_llseek(struct file *file, loff_t offset, int whence)
{
	struct inode *inode = file_inode(file), *lower = inode->i_private;
	struct file *realfile = file->private_data;
	const struct cred *oldcred;
	loff_t position;

	if (whence != SEEK_HOLE && whence != SEEK_DATA)
		return generic_file_llseek_size(file, offset, whence,
						lower->i_sb->s_maxbytes, i_size_read(lower));

	/* The lower filesystem knows which parts of a sparse file have data. */
	inode_lock(inode);
	realfile->f_pos = file->f_pos;
	oldcred = xetafs_override_creds(inode->i_sb);
	position = vfs_llseek(realfile, offset, whence);
	revert_creds(oldcred);
	if (position >= 0)
		file->f_pos = position;
	inode_unlock(inode);
	return position;
}

static struct file *xetafs_real_file(const struct file *file)
{
	struct file *realfile;
	int err;

	if (file->f_op->open != xetafs_open &&
	    file->f_op->open != xetafs_dir_open)
		return ERR_PTR(-EINVAL);

	realfile = file->private_data;

	/* Did the flags change since open? */
	if (unlikely((file->f_flags ^ realfile->f_flags) & XETAFS_SETFL_MASK)) {
		err = xetafs_change_flags(realfile, file->f_flags);
		if (err)
			return ERR_PTR(err);
	}

	return realfile;
}

/* The kernel's backing-file path preserves direct and asynchronous I/O as
 * well as the lower VFS events the replica watcher consumes.
 */
static ssize_t xetafs_read_iter(struct kiocb *iocb, struct iov_iter *iter)
{
	struct file *file = iocb->ki_filp, *lower = xetafs_real_file(file);
	struct xetafs_super_info *info = file_inode(file)->i_sb->s_fs_info;
	struct backing_file_ctx ctx = {
		.cred = info->creator_cred, .accessed = xetafs_file_accessed,
	};

	if (IS_ERR(lower))
		return PTR_ERR(lower);
	return backing_file_read_iter(lower, iter, iocb, iocb->ki_flags, &ctx);
}

static ssize_t xetafs_splice_read(struct file *file, loff_t *ppos,
				  struct pipe_inode_info *pipe, size_t len,
				  unsigned int flags)
{
	struct file *lower = xetafs_real_file(file);
	struct xetafs_super_info *info = file_inode(file)->i_sb->s_fs_info;
	struct backing_file_ctx ctx = {
		.cred = info->creator_cred, .accessed = xetafs_file_accessed,
	};
	struct kiocb iocb;
	ssize_t ret;

	if (IS_ERR(lower))
		return PTR_ERR(lower);
	init_sync_kiocb(&iocb, file);
	iocb.ki_pos = *ppos;
	ret = backing_file_splice_read(lower, &iocb, pipe, len, flags, &ctx);
	*ppos = iocb.ki_pos;
	return ret;
}

/* Called after completion, including writes queued by the lower filesystem. */
static void xetafs_end_write(struct kiocb *iocb, ssize_t written)
{
	struct inode *inode = file_inode(iocb->ki_filp);

	if (written > 0)
		xetafs_copyattr(inode->i_private, inode);
}

static ssize_t xetafs_write_iter(struct kiocb *iocb, struct iov_iter *iter)
{
	struct file *file = iocb->ki_filp, *lower = xetafs_real_file(file);
	struct inode *inode = file_inode(file);
	struct xetafs_super_info *info = inode->i_sb->s_fs_info;
	struct backing_file_ctx ctx = {
		.cred = info->creator_cred, .end_write = xetafs_end_write,
	};
	ssize_t ret;

	if (IS_ERR(lower))
		return PTR_ERR(lower);
	inode_lock(inode);
	xetafs_copyattr(inode->i_private, inode);
	ret = backing_file_write_iter(lower, iter, iocb, iocb->ki_flags, &ctx);
	inode_unlock(inode);
	return ret;
}

/* A lower file may report buffered write errors at close. */
static int xetafs_flush(struct file *file, fl_owner_t owner)
{
	struct file *lower = xetafs_real_file(file);
	const struct cred *oldcred;
	int err;

	if (IS_ERR(lower))
		return PTR_ERR(lower);
	if (!lower->f_op->flush)
		return 0;
	oldcred = xetafs_override_creds(file_inode(file)->i_sb);
	err = lower->f_op->flush(lower, owner);
	revert_creds(oldcred);
	return err;
}

static int xetafs_fsync(struct file *file, loff_t start, loff_t end,
			 int datasync)
{
	struct file *lowerfile;
	const struct cred *oldcred;
	int ret;

	lowerfile = xetafs_real_file(file);
	if (IS_ERR(lowerfile))
		return PTR_ERR(lowerfile);

	oldcred = xetafs_override_creds(file->f_path.dentry->d_sb);
	ret = vfs_fsync_range(lowerfile, start, end, datasync);
	revert_creds(oldcred);

	return ret;
}

static int xetafs_mmap(struct file *file, struct vm_area_struct *vma)
{
	struct xetafs_super_info *info = file_inode(file)->i_sb->s_fs_info;
	struct backing_file_ctx ctx = {
		.cred = info->creator_cred, .accessed = xetafs_file_accessed,
	};

	return backing_file_mmap(file->private_data, vma, &ctx);
}

static long xetafs_fallocate(struct file *file, int mode, loff_t offset,
			      loff_t len)
{
	struct inode *inode = file_inode(file);
	struct inode *loweri = inode->i_private;
	struct file *lowerfile;
	const struct cred *oldcred;
	int ret;

	lowerfile = xetafs_real_file(file);
	if (IS_ERR(lowerfile))
		return PTR_ERR(lowerfile);

	oldcred = xetafs_override_creds(file->f_path.dentry->d_sb);
	ret = vfs_fallocate(lowerfile, mode, offset, len);
	revert_creds(oldcred);

	/* Update size */
	xetafs_copyattr(loweri, inode);

	return ret;
}

static int xetafs_fadvise(struct file *file, loff_t offset, loff_t len,
			   int advice)
{
	struct file *lowerfile;
	const struct cred *oldcred;
	int ret;

	lowerfile = xetafs_real_file(file);
	if (IS_ERR(lowerfile))
		return PTR_ERR(lowerfile);

	oldcred = xetafs_override_creds(file->f_path.dentry->d_sb);
	ret = vfs_fadvise(lowerfile, offset, len, advice);
	revert_creds(oldcred);

	return ret;
}

enum xetafs_copyop {
	XETAFS_COPY,
	XETAFS_CLONE,
	XETAFS_DEDUPE,
};

static ssize_t xetafs_copyfile(struct file *file_in, loff_t pos_in,
				struct file *file_out, loff_t pos_out, u64 len,
				unsigned int flags, enum xetafs_copyop op)
{
	ssize_t ret;
	struct file *real_in, *real_out;
	const struct cred *oldcred;
	struct inode *inode_out = file_inode(file_out);
	struct inode *loweri = inode_out->i_private;

	real_out = xetafs_real_file(file_out);
	if (IS_ERR(real_out))
		return PTR_ERR(real_out);

	real_in = xetafs_real_file(file_in);
	if (IS_ERR(real_in))
		return PTR_ERR(real_in);

	oldcred = xetafs_override_creds(inode_out->i_sb);
	switch (op) {
	case XETAFS_COPY:
		ret = vfs_copy_file_range(real_in, pos_in, real_out, pos_out,
					  len, flags);
		break;

	case XETAFS_CLONE:
		ret = vfs_clone_file_range(real_in, pos_in, real_out, pos_out,
					   len, flags);
		break;

	case XETAFS_DEDUPE:
		ret = vfs_dedupe_file_range_one(real_in, pos_in, real_out,
						pos_out, len, flags);
		break;
	}
	revert_creds(oldcred);

	/* Update size */
	xetafs_copyattr(loweri, inode_out);

	return ret;
}

static ssize_t xetafs_copy_file_range(struct file *file_in, loff_t pos_in,
				       struct file *file_out, loff_t pos_out,
				       size_t len, unsigned int flags)
{
	return xetafs_copyfile(file_in, pos_in, file_out, pos_out, len, flags,
				XETAFS_COPY);
}

static loff_t xetafs_remap_file_range(struct file *file_in, loff_t pos_in,
				       struct file *file_out, loff_t pos_out,
				       loff_t len, unsigned int remap_flags)
{
	enum xetafs_copyop op;

	if (remap_flags & ~(REMAP_FILE_DEDUP | REMAP_FILE_ADVISORY))
		return -EINVAL;

	if (remap_flags & REMAP_FILE_DEDUP)
		op = XETAFS_DEDUPE;
	else
		op = XETAFS_CLONE;

	return xetafs_copyfile(file_in, pos_in, file_out, pos_out, len,
				remap_flags, op);
}

static int xetafs_iterate_shared(struct file *file, struct dir_context *ctx)
{
	const struct cred *oldcred;
	int err = -ENOTDIR;
	struct file *realfile = file->private_data;

	oldcred = xetafs_override_creds(file->f_path.dentry->d_sb);
	err = iterate_dir(realfile, ctx);
	revert_creds(oldcred);

	return err;
}

const struct file_operations xetafs_file_operations = {
	.open			= xetafs_open,
	.release		= xetafs_release,
	.flush			= xetafs_flush,
	.llseek			= xetafs_file_llseek,
	.read_iter		= xetafs_read_iter,
	.write_iter		= xetafs_write_iter,
	.fsync			= xetafs_fsync,
	.mmap			= xetafs_mmap,
	.fallocate		= xetafs_fallocate,
	.fadvise		= xetafs_fadvise,
	.copy_file_range	= xetafs_copy_file_range,
	.remap_file_range	= xetafs_remap_file_range,
	.splice_read		= xetafs_splice_read,
	.splice_write		= iter_file_splice_write,
};

const struct file_operations xetafs_dir_operations = {
	.open			= xetafs_dir_open,
	.release		= xetafs_dir_release,
	.fsync			= xetafs_fsync,
	.iterate_shared		= xetafs_iterate_shared,
	.llseek			= xetafs_dir_llseek,
	.read			= generic_read_dir,
};

static void xetafs_fill_inode(struct inode *inode, unsigned long ino,
			       umode_t mode, dev_t dev, struct dentry *dentry)
{
	struct inode *loweri;

	inode->i_ino = ino;
	inode->i_flags |= S_NOCMTIME;

	mode &= S_IFMT;
	inode->i_mode = mode;
	switch (mode & S_IFMT) {
	case S_IFDIR:
		inode->i_op = &xetafs_dir_inode_operations;
		inode->i_fop = &xetafs_dir_operations;
		break;
	case S_IFLNK:
		inode->i_op = &xetafs_symlink_inode_operations;
		break;
	case S_IFREG:
		inode->i_op = &xetafs_file_inode_operations;
		inode->i_fop = &xetafs_file_operations;
		break;
	default:
		inode->i_op = &xetafs_special_inode_operations;
		init_special_inode(inode, mode, dev);
		break;
	}

	if (!dentry)
		return;

	loweri = dentry->d_inode;
	if (!loweri->i_op->get_link)
		inode->i_opflags |= IOP_NOFOLLOW;

	xetafs_copyattr(loweri, inode);
}

static int xetafs_show_options(struct seq_file *m, struct dentry *dentry)
{
	struct super_block *sb = dentry->d_sb;
	struct xetafs_super_info *sbinfo = sb->s_fs_info;
	unsigned int i;

	if (sbinfo->own == XETAFS_OWN_DYNAMIC)
		seq_puts(m, ",own=dynamic");
	else if (sbinfo->own == XETAFS_OWN_FIXED)
		seq_printf(m, ",own=fixed:%u:%u",
			   from_kuid(sb->s_user_ns, sbinfo->fixed_kuid),
			   from_kgid(sb->s_user_ns, sbinfo->fixed_kgid));
	seq_printf(m, ",canonical=%u:%u",
			   from_kuid(sb->s_user_ns, sbinfo->canonical_kuid),
			   from_kgid(sb->s_user_ns, sbinfo->canonical_kgid));
	if (sbinfo->locks) {
		seq_printf(m, ",lockroot=%s,lockpaths=", sbinfo->lock_root);
		for (i = 0; i < sbinfo->locks->count; i++) {
			const struct xetafs_lock_pattern *p = &sbinfo->locks->patterns[i];

			if (i)
				seq_putc(m, ':');
			if (p->suffix)
				seq_putc(m, '*');
			seq_escape(m, p->name, " ");
		}
	}

	return 0;
}

static int xetafs_statfs(struct dentry *dentry, struct kstatfs *buf)
{
	struct super_block *sb = dentry->d_sb;
	struct xetafs_super_info *sbinfo = sb->s_fs_info;
	struct dentry *root = sb->s_root;
	struct dentry *realroot = root->d_fsdata;
	struct path realpath = { .mnt = sbinfo->mnt, .dentry = realroot };
	int err;

	err = vfs_statfs(&realpath, buf);
	if (err)
		return err;

	buf->f_type = sb->s_magic;

	return 0;
}

static void xetafs_evict_inode(struct inode *inode)
{
	struct inode *loweri = inode->i_private;

	clear_inode(inode);

	if (loweri)
		iput(loweri);
}

static void xetafs_free_super_info(struct xetafs_super_info *sbinfo)
{
	if (!sbinfo)
		return;

	if (sbinfo->mnt)
		mntput(sbinfo->mnt);
	if (sbinfo->creator_cred)
		put_cred(sbinfo->creator_cred);
	if (sbinfo->storage_cred)
		put_cred(sbinfo->storage_cred);
	kfree(sbinfo->locks);
	kfree(sbinfo->lock_root);
	kfree(sbinfo);
}

/* Release the mount's pinned lower filesystem and credentials. */
static void xetafs_put_super(struct super_block *sb)
{
	struct xetafs_super_info *sbinfo = sb->s_fs_info;

	xetafs_free_super_info(sbinfo);
	sb->s_fs_info = NULL;
}

static const struct xattr_handler xetafs_xattr_handler = {
	.prefix = "",
	.get    = xetafs_xattr_get,
	.set    = xetafs_xattr_set,
};

const struct xattr_handler *xetafs_xattr_handlers[] = {
	&xetafs_xattr_handler,
	NULL
};

/* Mount options are immutable. The presentation may become read-only. */
static int xetafs_reconfigure(struct fs_context *fc)
{
	struct super_block *sb = fc->root->d_sb;
	struct xetafs_super_info *new = fc->fs_private;

	if (new->supplied_options)
		return -EINVAL;
	if ((sb->s_flags & SB_RDONLY) && (fc->sb_flags_mask & SB_RDONLY) &&
	    !(fc->sb_flags & SB_RDONLY))
		return -EPERM;
	return 0;
}

static const struct super_operations xetafs_super_ops = {
	.put_super	= xetafs_put_super,
	.show_options	= xetafs_show_options,
	.statfs		= xetafs_statfs,
	.evict_inode	= xetafs_evict_inode,
};

/* Transfers the parsed context into one newly created stacking mount. */
static int xetafs_fill_super(struct super_block *sb, struct fs_context *fc)
{
	int err;
	struct path path = {};
	struct kstat stat;
	struct cred *mount_cred, *storage_cred;
	struct inode *inode = NULL;
	struct dentry *dentry = NULL;
	struct xetafs_super_info *sbinfo = fc->fs_private;

	if (!fc->source)
		return -EINVAL;

	err = xetafs_validate_options(sbinfo);
	if (err)
		return err;

	/* From here the superblock, not the fs_context, owns this state. */
	sb->s_fs_info = sbinfo;
	fc->fs_private = NULL;

	/* Only the guest mount agent may present a lower filesystem. */
	if (!capable(CAP_SYS_ADMIN)) {
		err = -EPERM;
		goto out_free_info;
	}
	err = kern_path(fc->source, LOOKUP_FOLLOW, &path);
	if (err)
		goto out_free_info;
	if (!d_is_dir(path.dentry)) {
		err = -ENOTDIR;
		goto out_put_path;
	}
	if (is_idmapped_mnt(path.mnt) ||
	    path.mnt->mnt_sb->s_magic == XETAFS_SUPER_MAGIC) {
		err = -EINVAL;
		goto out_put_path;
	}

	/* Keep all lower lookups and mutations on this pinned mount. */
	mount_cred = prepare_creds();
	if (!mount_cred) {
		err = -ENOMEM;
		goto out_put_path;
	}
	cap_lower(mount_cred->cap_effective, CAP_SYS_RESOURCE);
	sbinfo->creator_cred = mount_cred;
	storage_cred = prepare_creds();
	if (!storage_cred) {
		err = -ENOMEM;
		goto out_put_path;
	}
	cap_lower(storage_cred->cap_effective, CAP_SYS_RESOURCE);
	storage_cred->fsuid = sbinfo->canonical_kuid;
	storage_cred->fsgid = sbinfo->canonical_kgid;
	sbinfo->storage_cred = storage_cred;
	sbinfo->mnt = mntget(path.mnt);
	dentry = dget(path.dentry);
	sb->s_iflags |= SB_I_NODEV;
	if (__mnt_is_readonly(path.mnt))
		sb->s_flags |= SB_RDONLY;

	sb->s_stack_depth = dentry->d_sb->s_stack_depth + 1;
	if (sb->s_stack_depth > FILESYSTEM_MAX_STACK_DEPTH) {
		printk(KERN_ERR "xetafs: maximum stacking depth exceeded\n");
		err = -EINVAL;
		goto out_put_path;
	}

	sb->s_magic = XETAFS_SUPER_MAGIC;
	sb->s_maxbytes = MAX_LFS_FILESIZE;
	/* The VFS truncates explicit timestamps using the upper superblock
	 * before calling setattr. Preserve the precision and range of storage.
	 */
	sb->s_time_gran = dentry->d_sb->s_time_gran;
	sb->s_time_min = dentry->d_sb->s_time_min;
	sb->s_time_max = dentry->d_sb->s_time_max;
	sb->s_op = &xetafs_super_ops;
	sb->s_xattr = xetafs_xattr_handlers;
	set_default_d_op(sb, &xetafs_dentry_ops);

	/* Read current lower attributes before the root copies its access bits. */
	err = vfs_getattr_nosec(&path, &stat, STATX_BASIC_STATS,
				AT_STATX_SYNC_AS_STAT);
	if (err)
		goto out_put_path;
	inode = xetafs_get_inode(sb, dentry);
	if (!inode) {
		err = -ENOMEM;
		goto out_put_path;
	}
	sb->s_root = d_make_root(inode);
	if (!sb->s_root) {
		err = -ENOMEM;
		goto out_put_path;
	}

	sb->s_root->d_fsdata = dentry;
	xetafs_copyattr(dentry->d_inode, sb->s_root->d_inode);

	dentry = NULL;
	err = 0;

out_put_path:
	path_put(&path);

	dput(dentry);

out_free_info:
	if (err) {
		xetafs_free_super_info(sbinfo);
		sb->s_fs_info = NULL;
	}

	return err;
}

/* Creates an anonymous superblock through the current kernel mount API. */
static int xetafs_get_tree(struct fs_context *fc)
{
	return get_tree_nodev(fc, xetafs_fill_super);
}

/* Releases parsed options when a mount fails before ownership transfer. */
static void xetafs_free_context(struct fs_context *fc)
{
	xetafs_free_super_info(fc->fs_private);
}

/* The common parser accepts both mount(2) strings and fsconfig parameters. */
static const struct fs_context_operations xetafs_context_ops = {
	.free		= xetafs_free_context,
	.parse_param	= xetafs_parse_param,
	.get_tree	= xetafs_get_tree,
	.reconfigure	= xetafs_reconfigure,
};

/* Installs the same defaults for ordinary mounts and remount requests. */
static int xetafs_init_fs_context(struct fs_context *fc)
{
	struct xetafs_super_info *sbinfo;

	sbinfo = kzalloc(sizeof(*sbinfo), GFP_KERNEL);
	if (!sbinfo)
		return -ENOMEM;

	sbinfo->fixed_kuid = INVALID_UID;
	sbinfo->fixed_kgid = INVALID_GID;
	sbinfo->canonical_kuid = INVALID_UID;
	sbinfo->canonical_kgid = INVALID_GID;

	fc->fs_private = sbinfo;
	fc->ops = &xetafs_context_ops;
	return 0;
}

static struct file_system_type xetafs_type = {
	.owner		= THIS_MODULE,
	.name		= "xetafs",
	.init_fs_context = xetafs_init_fs_context,
	.parameters	= xetafs_parameters,
	.kill_sb	= kill_anon_super,
};

static int __init xetafs_init(void)
{
	int err;

	/* The upcall device must exist before a lock-enabled mount registers. */
	err = misc_register(&xetafs_dev);
	if (err)
		return err;


	err = register_filesystem(&xetafs_type);
	if (err)
		misc_deregister(&xetafs_dev);

	return err;
}

static void __exit xetafs_exit(void)
{
	unregister_filesystem(&xetafs_type);
	misc_deregister(&xetafs_dev);
}

MODULE_ALIAS_FS("xetafs");
MODULE_AUTHOR("James Bottomley");
MODULE_AUTHOR("Seth Forshee <seth.forshee@canonical.com>");
MODULE_AUTHOR("Christian Brauner <christian.brauner@ubuntu.com>");
MODULE_DESCRIPTION("xetaplex guest stacking filesystem");
MODULE_LICENSE("GPL v2");
module_init(xetafs_init)
module_exit(xetafs_exit)
