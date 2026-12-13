/* SPDX-License-Identifier: GPL-2.0 */
/* Stand-in for the VCHIQ bus: the codec driver becomes a platform driver. */
#include <linux/platform_device.h>
#include <linux/module.h>
#define vchiq_device platform_device
#define vchiq_driver platform_driver
#define vchiq_set_drvdata platform_set_drvdata
#define vchiq_get_drvdata platform_get_drvdata
#define module_vchiq_driver(d) \
static struct platform_device *fake_dev; \
static int __init fake_init(void) { int r = platform_driver_register(&d); if (r) return r; \
	fake_dev = platform_device_register_simple("bcm2835-codec", -1, NULL, 0); return PTR_ERR_OR_ZERO(fake_dev); } \
static void __exit fake_exit(void) { platform_device_unregister(fake_dev); platform_driver_unregister(&d); } \
module_init(fake_init); module_exit(fake_exit)
struct vb2_queue; struct vb2_buffer; struct dma_buf;
int vb2_core_expbuf_dmabuf(struct vb2_queue *q, unsigned int type, struct vb2_buffer *vb, unsigned int plane,
			   unsigned int flags, struct dma_buf **dmabuf);
#include <linux/videodev2.h>
#ifndef V4L2_PIX_FMT_NV12_COL128
#define V4L2_PIX_FMT_NV12_COL128 v4l2_fourcc('N', 'C', '1', '2')
#endif
