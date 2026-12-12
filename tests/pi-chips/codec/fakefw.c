// SPDX-License-Identifier: GPL-2.0
/* Stand-in for mmal-vchiq.c and the VideoCore firmware under the unmodified bcm2835-v4l2-codec.c.
 * With decode.py running, it decodes for real: the program reads the H.264 from /dev/fakefw and writes the pictures back.
 * Without it, each picture has lines of rising brightness, or stays as it is (empty=1, for measurements). */
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/poll.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/version.h>
#include <linux/workqueue.h>
#include <linux/delay.h>
#include <linux/dma-buf.h>
#include <media/videobuf2-v4l2.h>
#include "fake_bus.h"
#include "../../../platform/raspberrypi/vchiq-mmal/mmal-encodings.h"
#include "../../../platform/raspberrypi/vchiq-mmal/mmal-msg.h"
#include "../../../platform/raspberrypi/vchiq-mmal/mmal-parameters.h"
#include "../../../platform/raspberrypi/vchiq-mmal/mmal-vchiq.h"

static int event = 1; module_param(event, int, 0644);
MODULE_PARM_DESC(event, "0: no format change event, 1: one for the first picture, N>1: also every N pictures");
static int latency; module_param(latency, int, 0644);
MODULE_PARM_DESC(latency, "pictures that stay inside, only without decode.py");
static int delay_ms = 3; module_param(delay_ms, int, 0644);
static int pace_ms; module_param(pace_ms, int, 0644);
MODULE_PARM_DESC(pace_ms, "each decoder needs this long for a picture. 0: as fast as it can");
static int inside = 8; module_param(inside, int, 0644);
MODULE_PARM_DESC(inside, "pictures that the decoder takes before it is done with the first one");
static bool no_pts; module_param(no_pts, bool, 0644);
MODULE_PARM_DESC(no_pts, "1: the pictures come out without their time stamps");
static int color = 709; module_param(color, int, 0644);
static int maxdec = 100; module_param(maxdec, int, 0644);
MODULE_PARM_DESC(maxdec, "no more decoder components than this, as when gpu_mem is used up");
static int nv12 = 1; module_param(nv12, int, 0644);
MODULE_PARM_DESC(nv12, "0: the firmware knows only YU12");
static int dead; module_param(dead, int, 0644);
MODULE_PARM_DESC(dead, "1: take the H.264 and give no pictures");
static bool empty; module_param(empty, bool, 0644);
static int components; module_param(components, int, 0444);
static int pictures_lost; module_param(pictures_lost, int, 0644);
static atomic_t decoders = ATOMIC_INIT(0);

struct vchiq_mmal_instance { struct mutex lock; };
#define FIFO 1024
struct pic { struct list_head list; u32 w, h; u8 data[]; };
struct job { struct list_head list; u32 head[4]; u8 data[]; };		/* head: decoder, 1 = it is gone, length, 0 */
struct fw {
	struct vchiq_mmal_component c;
	struct list_head all;
	u32 id;
	bool decode;
	struct mutex lock;
	struct list_head in, out, pics;
	s64 pts[FIFO];
	unsigned int head, n, seq, pictures;
	bool announced, stalled, eos;
	unsigned long ready;	/* when the next picture may come out, in jiffies */
	struct delayed_work work;
	struct mmal_buffer ev;
	struct mmal_msg_event_format_changed change;
};
static LIST_HEAD(all); static LIST_HEAD(jobs);
static DEFINE_MUTEX(all_lock);	/* before a lock of one fw */
static DEFINE_MUTEX(job_lock);	/* after a lock of one fw */
static DECLARE_WAIT_QUEUE_HEAD(job_wait);
static int helper;

static void done(struct vchiq_mmal_port *p, struct mmal_buffer *b)
{
	atomic_dec(&p->buffers_with_vpu);
	p->buffer_cb(NULL, p, 0, b);
}

static void kick(struct fw *f) { mod_delayed_work(system_dfl_wq, &f->work, msecs_to_jiffies(delay_ms)); }

static void send_job(struct fw *f, int gone, const void *data, u32 len)
{
	struct job *j = kvmalloc(sizeof(*j) + len, GFP_KERNEL);
	if (!j) return;
	j->head[0] = f->id; j->head[1] = gone; j->head[2] = len; j->head[3] = 0;
	if (len) memcpy(j->data, data, len);
	mutex_lock(&job_lock); list_add_tail(&j->list, &jobs); mutex_unlock(&job_lock);
	wake_up(&job_wait);
}

static void draw(struct fw *f, struct vchiq_mmal_port *out, struct mmal_buffer *b, struct pic *pic)
{
	u32 y, x, bpl = out->es.video.width, h = out->es.video.height;
	u8 *o = b->buffer, *uv = o + bpl * h;
	bool planar = out->format.encoding == MMAL_ENCODING_I420;

	if (!o || b->length > b->buffer_size) { pr_err("fakefw: buffer too small %lu < %lu\n", b->buffer_size, b->length); return; }
	if (pic) {
		const u8 *i = pic->data, *c = i + pic->w * pic->h;
		for (y = 0; y < pic->h && y < h; y++) memcpy(o + y * bpl, i + y * pic->w, min(pic->w, bpl));
		for (y = 0; y < pic->h / 2; y++, c += pic->w)
			if (planar)
				for (x = 0; x < pic->w / 2; x++) { uv[y * bpl / 2 + x] = c[2 * x]; uv[(h / 2 + y) * bpl / 2 + x] = c[2 * x + 1]; }
			else
				memcpy(uv + y * bpl, c, min(pic->w, bpl));
	} else if (!empty) {
		for (y = 0; y < h; y++) memset(o + y * bpl, 16 + (y + f->pictures) % 200, bpl);
		memset(uv, 128, h * bpl / 2);
	}
}

static void fw_work(struct work_struct *w)
{
	struct fw *f = container_of(w, struct fw, work.work);
	struct vchiq_mmal_port *in = &f->c.input[0], *out = &f->c.output[0];
	struct mmal_buffer *b;
	struct pic *pic;
	bool send, more, wait;

	for (;;) {
		more = false;
		/* input */
		mutex_lock(&f->lock);
		b = NULL;
		if (f->n < inside && !list_empty(&f->in)) {
			b = list_first_entry(&f->in, struct mmal_buffer, list);
			list_del(&b->list);
		}
		send = false;
		if (b) {
			more = true;
			if (b->length) {
				f->pts[(f->head + f->n++) % FIFO] = b->pts;
				f->seq++;
				if (helper && f->decode) send_job(f, 0, b->buffer, b->length);
				if (event && (!f->announced || (event > 1 && f->seq % event == 0)) && out->enabled && !f->stalled)
					f->announced = f->stalled = send = true;
			}
			if (b->mmal_flags & MMAL_BUFFER_HEADER_FLAG_EOS)
				f->eos = true;
		}
		mutex_unlock(&f->lock);
		if (b)
			done(in, b);
		if (send) {
			struct mmal_msg_event_format_changed *c = &f->change;
			memset(c, 0, sizeof(*c));
			c->format.type = MMAL_ES_TYPE_VIDEO;
			c->format.encoding = out->format.encoding;
			c->es.video = out->es.video;
			c->es.video.par.numerator = c->es.video.par.denominator = 1;
			c->es.video.color_space = color == 709 ? MMAL_COLOR_SPACE_ITUR_BT709 : color == 601 ? MMAL_COLOR_SPACE_ITUR_BT601 : 0;
			c->buffer_size_min = c->buffer_size_recommended = out->es.video.width * out->es.video.height * 3 / 2;
			c->buffer_num_min = c->buffer_num_recommended = 1;
			f->ev.buffer = c; f->ev.cmd = MMAL_EVENT_FORMAT_CHANGED;
			out->buffer_cb(NULL, out, 0, &f->ev);
		}
		/* output */
		mutex_lock(&f->lock);
		b = NULL; pic = NULL;
		wait = pace_ms && time_before(jiffies, f->ready);
		if (out->enabled && !f->stalled && !list_empty(&f->out) && !dead && !wait) {
			if (helper) pic = list_first_entry_or_null(&f->pics, struct pic, list);
			if (helper ? !!pic : f->n > latency || (f->eos && f->n)) {
				b = list_first_entry(&f->out, struct mmal_buffer, list);
				list_del(&b->list);
				if (pic) list_del(&pic->list);
				b->pts = no_pts ? 0 : f->pts[f->head % FIFO];
				if (f->n) { f->head++; f->n--; }
				f->pictures++;
				f->ready = jiffies + msecs_to_jiffies(pace_ms);
				b->cmd = 0; b->mmal_flags = MMAL_BUFFER_HEADER_FLAG_FRAME_END;
				b->length = out->es.video.width * out->es.video.height * 3 / 2;
			} else if (f->eos && !f->n) {
				b = list_first_entry(&f->out, struct mmal_buffer, list);
				list_del(&b->list);
				b->cmd = 0; b->length = 0; b->mmal_flags = MMAL_BUFFER_HEADER_FLAG_EOS; f->eos = false;
			}
		}
		if (dead) { f->n = 0; }
		mutex_unlock(&f->lock);
		if (b) {
			more = true;
			if (b->length) draw(f, out, b, pic);
			done(out, b);
		}
		kvfree(pic);
		if (!more) {
			if (wait) mod_delayed_work(system_dfl_wq, &f->work, f->ready - jiffies);
			return;
		}
	}
}

/* ---------------------------------------------------------------- the decoder program */
static int dev_open(struct inode *i, struct file *f) { if (helper) return -EBUSY; helper = 1; return 0; }
static int dev_release(struct inode *i, struct file *f) { helper = 0; return 0; }

static ssize_t dev_read(struct file *f, char __user *to, size_t size, loff_t *at)
{
	struct job *j = NULL;
	ssize_t len;

	if (wait_event_interruptible(job_wait, !list_empty(&jobs))) return -ERESTARTSYS;
	mutex_lock(&job_lock);
	j = list_first_entry_or_null(&jobs, struct job, list);
	if (j) list_del(&j->list);
	mutex_unlock(&job_lock);
	if (!j) return -EAGAIN;
	len = 16 + j->head[2];
	if (len > size || copy_to_user(to, j->head, len)) len = -EFAULT;
	kvfree(j);
	return len;
}

static ssize_t dev_write(struct file *file, const char __user *from, size_t size, loff_t *at)
{
	u32 head[4]; struct fw *f, *g; struct pic *pic, *old; u32 bytes; int n = 0;

	if (size < 16 || copy_from_user(head, from, 16)) return -EFAULT;
	bytes = head[1] * head[2] * 3 / 2;
	if (head[1] > 1920 || head[2] > 1920 || size != 16 + bytes) return -EINVAL;
	pic = kvmalloc(sizeof(*pic) + bytes, GFP_KERNEL);
	if (!pic || copy_from_user(pic->data, from + 16, bytes)) { kvfree(pic); return -EFAULT; }
	pic->w = head[1]; pic->h = head[2];
	mutex_lock(&all_lock);
	f = NULL;
	list_for_each_entry(g, &all, all) if (g->id == head[0]) f = g;
	if (f) {
		mutex_lock(&f->lock);
		list_add_tail(&pic->list, &f->pics);
		list_for_each_entry(old, &f->pics, list) n++;
		if (n > inside) { old = list_first_entry(&f->pics, struct pic, list); list_del(&old->list); kvfree(old); pictures_lost++; }
		mutex_unlock(&f->lock);
		mod_delayed_work(system_dfl_wq, &f->work, 0);
	} else
		kvfree(pic);
	mutex_unlock(&all_lock);
	return size;
}

static const struct file_operations dev_ops = { .owner = THIS_MODULE, .open = dev_open, .release = dev_release, .read = dev_read, .write = dev_write };
static struct miscdevice dev = { .minor = MISC_DYNAMIC_MINOR, .name = "fakefw", .fops = &dev_ops };

/* ---------------------------------------------------------------- mmal-vchiq.c */
int vb2_core_expbuf_dmabuf(struct vb2_queue *q, unsigned int type, struct vb2_buffer *vb, unsigned int plane,
			   unsigned int flags, struct dma_buf **dmabuf)
{
	struct dma_buf *d = q->mem_ops->get_dmabuf(vb, vb->planes[plane].mem_priv, flags & O_ACCMODE);
	if (IS_ERR_OR_NULL(d))
		return -EINVAL;
	*dmabuf = d;
	return 0;
}

static void info(struct vchiq_mmal_port *p)
{
	p->minimum_buffer.num = p->recommended_buffer.num = 1;
	p->minimum_buffer.size = p->es.video.width ? p->es.video.width * p->es.video.height * 3 / 2 : 80 << 10;
	if (!p->current_buffer.num)
		p->current_buffer.num = 1;
}

static void port(struct fw *f, struct vchiq_mmal_port *p, u32 type)
{
	p->type = type; p->component = &f->c;
	spin_lock_init(&p->slock); INIT_LIST_HEAD(&p->buffers);
	info(p);
}

int vchiq_mmal_init(struct device *d, struct vchiq_mmal_instance **i)
{
	static bool once;
	if (!once) { once = true; if (misc_register(&dev)) pr_err("fakefw: no /dev/fakefw\n"); }
	*i = kzalloc(sizeof(**i), GFP_KERNEL); if (!*i) return -ENOMEM;
	mutex_init(&(*i)->lock); components++;
	return 0;
}
int vchiq_mmal_finalise(struct vchiq_mmal_instance *i) { kfree(i); if (!--components) misc_deregister(&dev); return 0; }

int vchiq_mmal_component_init(struct vchiq_mmal_instance *i, const char *name, struct vchiq_mmal_component **out)
{
	struct fw *f; static u32 ids;
	bool decode = !strcmp(name, "ril.video_decode");
	if (decode && atomic_inc_return(&decoders) > maxdec) {
		atomic_dec(&decoders);
		pr_err("fakefw: failed to create component -12 (Not enough GPU mem?)\n");
		return -ENOMEM;
	}
	f = kzalloc(sizeof(*f), GFP_KERNEL);
	if (!f) return -ENOMEM;
	f->decode = decode;
	mutex_init(&f->lock); INIT_LIST_HEAD(&f->in); INIT_LIST_HEAD(&f->out); INIT_LIST_HEAD(&f->pics);
	INIT_DELAYED_WORK(&f->work, fw_work);
	f->c.inputs = f->c.outputs = 1;
	port(f, &f->c.control, MMAL_PORT_TYPE_CONTROL);
	port(f, &f->c.input[0], MMAL_PORT_TYPE_INPUT);
	port(f, &f->c.output[0], MMAL_PORT_TYPE_OUTPUT);
	mutex_lock(&all_lock); f->id = ++ids; list_add(&f->all, &all); mutex_unlock(&all_lock);
	*out = &f->c;
	return 0;
}
int vchiq_mmal_component_finalise(struct vchiq_mmal_instance *i, struct vchiq_mmal_component *c)
{
	struct fw *f = container_of(c, struct fw, c); struct pic *p, *t;
	mutex_lock(&all_lock); list_del(&f->all); mutex_unlock(&all_lock);
	cancel_delayed_work_sync(&f->work);
	if (helper && f->decode) send_job(f, 1, NULL, 0);
	list_for_each_entry_safe(p, t, &f->pics, list) kvfree(p);
	if (f->decode) atomic_dec(&decoders);
	kfree(f);
	return 0;
}
int vchiq_mmal_component_enable(struct vchiq_mmal_instance *i, struct vchiq_mmal_component *c) { c->enabled = true; return 0; }
int vchiq_mmal_component_disable(struct vchiq_mmal_instance *i, struct vchiq_mmal_component *c) { c->enabled = false; return 0; }

int vchiq_mmal_port_enable(struct vchiq_mmal_instance *i, struct vchiq_mmal_port *p, vchiq_mmal_buffer_cb cb)
{
	struct fw *f = container_of(p->component, struct fw, c);
	struct mmal_buffer *b, *t;
	if (p->enabled) return 0;
	p->buffer_cb = cb;
	atomic_set(&p->buffers_with_vpu, 0);
	mutex_lock(&f->lock);
	p->enabled = true;
	list_for_each_entry_safe(b, t, &p->buffers, list) {
		list_move_tail(&b->list, p->type == MMAL_PORT_TYPE_INPUT ? &f->in : &f->out);
		atomic_inc(&p->buffers_with_vpu);
	}
	if (p->type == MMAL_PORT_TYPE_OUTPUT) f->stalled = false;	/* the client took the new format */
	mutex_unlock(&f->lock);
	info(p);
	kick(f);
	return 0;
}
int vchiq_mmal_port_disable(struct vchiq_mmal_instance *i, struct vchiq_mmal_port *p)
{
	struct fw *f = container_of(p->component, struct fw, c);
	struct mmal_buffer *b, *t;
	LIST_HEAD(back);
	if (!p->enabled) return 0;
	p->enabled = false;
	cancel_delayed_work_sync(&f->work);
	mutex_lock(&f->lock);
	list_splice_init(p->type == MMAL_PORT_TYPE_INPUT ? &f->in : &f->out, &back);
	if (p->type == MMAL_PORT_TYPE_INPUT) { f->n = 0; f->eos = false; }	/* flush */
	mutex_unlock(&f->lock);
	list_for_each_entry_safe(b, t, &back, list) {
		list_del(&b->list);
		b->length = 0; b->mmal_flags = 0; b->cmd = 0;
		done(p, b);
	}
	list_for_each_entry_safe(b, t, &p->buffers, list) {
		list_del(&b->list);
		b->length = 0; b->mmal_flags = 0; b->cmd = 0;
		p->buffer_cb(NULL, p, 0, b);
	}
	info(p);
	kick(f);
	return 0;
}
int vchiq_mmal_port_parameter_set(struct vchiq_mmal_instance *i, struct vchiq_mmal_port *p, u32 id, void *v, u32 size)
{ return 0; }
int vchiq_mmal_port_parameter_get(struct vchiq_mmal_instance *i, struct vchiq_mmal_port *p, u32 id, void *v, u32 *size)
{
	/* the order of a Pi 3, see forum topic 234778: YU12, YV12, NV12, NV21, ... */
	static const u32 raw[] = { MMAL_ENCODING_I420, MMAL_ENCODING_YV12, MMAL_ENCODING_RGB16, MMAL_ENCODING_NV12, MMAL_ENCODING_NV21 };
	static const u32 coded[] = { MMAL_ENCODING_H264, MMAL_ENCODING_MJPEG, MMAL_ENCODING_MP4V, MMAL_ENCODING_H263 };
	struct fw *f = container_of(p->component, struct fw, c);
	if (id == MMAL_PARAMETER_SUPPORTED_ENCODINGS) {
		const u32 *l = raw; u32 n = nv12 ? sizeof(raw) : 3 * 4;
		if (f->decode && p->type == MMAL_PORT_TYPE_INPUT) { l = coded; n = sizeof(coded); }
		memcpy(v, l, n); *size = n;
	} else
		memset(v, 0, *size);
	return 0;
}
int vchiq_mmal_port_set_format(struct vchiq_mmal_instance *i, struct vchiq_mmal_port *p) { info(p); return 0; }

int vchiq_mmal_submit_buffer(struct vchiq_mmal_instance *i, struct vchiq_mmal_port *p, struct mmal_buffer *b)
{
	struct fw *f = container_of(p->component, struct fw, c);
	mutex_lock(&f->lock);
	if (p->enabled) {
		atomic_inc(&p->buffers_with_vpu);
		list_add_tail(&b->list, p->type == MMAL_PORT_TYPE_INPUT ? &f->in : &f->out);
	} else
		list_add_tail(&b->list, &p->buffers);
	mutex_unlock(&f->lock);
	kick(f);
	return 0;
}
int mmal_vchi_buffer_init(struct vchiq_mmal_instance *i, struct mmal_buffer *b) { return 0; }
int mmal_vchi_buffer_cleanup(struct mmal_buffer *b) { return 0; }
