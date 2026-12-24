/*
    EIBD eib bus access and management daemon
    Copyright (C) 2005-2011 Martin Koegler <mkoegler@auto.tuwien.ac.at>

    cEMI support for USB
    Copyright (C) 2013 Meik Felser <felser@cs.fau.de>

    This program is free software; you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation; either version 2 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program; if not, write to the Free Software
    Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
*/

#include "cemi.h"

#include "emi.h"

#define M_PropRead_req 0xFC
#define M_PropRead_con 0xFB
#define M_PropWrite_req 0xF6
#define M_PropWrite_con 0xF5

#define OT_DEVICE 0
#define OT_CEMI_SERVER 8
#define PID_COMM_MODE 52
#define PID_SUBNET_ADDR 57
#define PID_DEVICE_ADDR 58

/** Some interfaces may not reply. All steps must fit into reset_timer. */
#define REPLY_TIMEOUT 0.5

unsigned int
CEMIDriver::maxPacketLen() const
{
  return 50;
}

CEMIDriver::CEMIDriver (LowLevelIface* c, IniSectionPtr& s, LowLevelDriver *i) : EMI_Common(c,s,i)
{
  t->setAuxName("CEMI");
  sendLocal_done.set<CEMIDriver,&CEMIDriver::sendLocal_done_cb>(this);
  reset_timer.set<CEMIDriver,&CEMIDriver::reset_timer_cb>(this);
  reply_timer.set<CEMIDriver,&CEMIDriver::reply_timer_cb>(this);

  // Read address from config - format: X.Y.Z in "addr" key
  std::string addrStr = cfg->value("addr", "");
  if (!addrStr.empty())
    {
      int a, b, c;
      if (sscanf(addrStr.c_str(), "%d.%d.%d", &a, &b, &c) == 3)
        {
          config_addr = ((a & 0x0f) << 12) | ((b & 0x0f) << 8) | (c & 0xff);
          config_addr_set = true;
        }
    }
}

void
CEMIDriver::sendLocal_done_cb(bool success)
{
  if (!success || sendLocal_done_next == N_bad)
    stop(true);
  else if (sendLocal_done_next == N_down)
    LowLevelFilter::stopped(false);
  else if (sendLocal_done_next == N_up)
    open_done();
  else if (sendLocal_done_next == N_reset)
    EMI_Common::started();
}

void CEMIDriver::cmdEnterMonitor()
{
  stop(true);
}
void CEMIDriver::cmdLeaveMonitor()
{
  stop(true);
}
void CEMIDriver::cmdOpen()
{
  open_done();
}
void CEMIDriver::cmdClose()
{
  LowLevelFilter::stop(false);
}

void CEMIDriver::stopped(bool err)
{
  reset_timer.stop();
  reply_timer.stop();
  after_reset = false;
  EMI_Common::stopped(err);
}

void CEMIDriver::started()
{
  if (after_reset || !prepare_open()) // we're already at it, or not yet
    return;
  after_reset = true;
  init_step = 0;
  init_prop = 0;
  init_sent = false;
  init_replied = false;
  read_subnet = -1;
  read_device = -1;
  reset_timer.start(3.0, 0);  // Longer timeout for multi-step init
  sendReset();
}

void CEMIDriver::reset_timer_cb(ev::timer &, int)
{
  ERRORPRINTF(t, E_ERROR | 44, "reset timed out");
  stop(true);
}

void CEMIDriver::do_send_Next()
{
  if (after_reset)
    {
      // The request has been sent (or the reset is done, in step 0).
      // Wait for the reply, unless it was faster.
      init_sent = true;
      if (init_step == 0 || init_replied)
        next_init_step();
      else
        reply_timer.start(REPLY_TIMEOUT, 0);
    }
  else
    EMI_Common::do_send_Next();
}

void CEMIDriver::reply_timer_cb(ev::timer &, int)
{
  TRACEPRINTF(t, 1, "No reply for property %d", init_prop);
  next_init_step();
}

void CEMIDriver::send_prop(uint8_t mc, uint8_t object, uint8_t prop, int value)
{
  CArray msg;

  msg.resize(value < 0 ? 7 : 8);
  msg[0] = mc;     // M_PropRead.req / M_PropWrite.req
  msg[1] = 0x00;   // Object Type High
  msg[2] = object; // Object Type Low
  msg[3] = 0x01;   // Object Instance
  msg[4] = prop;
  msg[5] = 0x10;   // NoE=1, SIx high
  msg[6] = 0x01;   // SIx low
  if (value >= 0)
    msg[7] = value;

  init_prop = prop;
  init_sent = false;
  init_replied = false;
  iface->send_Data(msg);
}

void CEMIDriver::next_init_step()
{
  reply_timer.stop();
  switch (init_step++)
    {
    case 0: // Data Link Layer mode
      send_prop(M_PropWrite_req, OT_CEMI_SERVER, PID_COMM_MODE, 0);
      break;

    case 1:
      send_prop(M_PropRead_req, OT_DEVICE, PID_SUBNET_ADDR);
      break;

    case 2:
      send_prop(M_PropRead_req, OT_DEVICE, PID_DEVICE_ADDR);
      break;

    case 3: // check the address
      {
        bool known = read_subnet >= 0 && read_device >= 0;
        eibaddr_t usb_addr = known ? (read_subnet << 8) | read_device : 0;

        if (!config_addr_set)
          ERRORPRINTF(t, E_WARNING | 45,
                      "No addr configured; group communication works but individual addressing may fail");
        else if (!known)
          ERRORPRINTF(t, E_WARNING | 167,
                      "Cannot read the interface's address - individual addressing may fail");
        else if (usb_addr == 0x0000 || usb_addr == 0xFFFF)
          {
            TRACEPRINTF(t, 1, "USB interface unconfigured, setting address to %s",
                        FormatEIBAddr(config_addr));
            send_prop(M_PropWrite_req, OT_DEVICE, PID_SUBNET_ADDR, config_addr >> 8);
            break;
          }
        else if (usb_addr != config_addr)
          // warn but don't overwrite
          ERRORPRINTF(t, E_WARNING | 46,
                      "USB interface has address %s but config specifies %s - individual addressing may fail",
                      FormatEIBAddr(usb_addr), FormatEIBAddr(config_addr));
        init_done();
      }
      break;

    case 4:
      send_prop(M_PropWrite_req, OT_DEVICE, PID_DEVICE_ADDR, config_addr & 0xFF);
      break;

    default:
      init_done();
      break;
    }
}

void CEMIDriver::init_done()
{
  after_reset = false;
  reset_timer.stop();
  EMI_Common::started();
}

void CEMIDriver::recv_Data(CArray& c)
{
  if (after_reset && c.size() >= 7 &&
      (c[0] == M_PropRead_con || c[0] == M_PropWrite_con))
    {
      // Without elements, this is an error message
      if (c[0] == M_PropRead_con && c.size() >= 8 && (c[5] & 0xF0) != 0)
        {
          TRACEPRINTF(t, 2, "Property %d: 0x%02X", c[4], c[7]);
          if (c[4] == PID_SUBNET_ADDR)
            read_subnet = c[7];
          else if (c[4] == PID_DEVICE_ADDR)
            read_device = c[7];
        }
      if (c[4] != init_prop || init_replied)
        {
          TRACEPRINTF(t, 2, "Late reply for property %d", c[4]);
          return;
        }
      init_replied = true;
      if (init_sent)
        next_init_step();
      return;
    }

  // Call parent handler for all other messages
  EMI_Common::recv_Data(c);
}

const uint8_t *
CEMIDriver::getIndTypes() const
{
  static const uint8_t indTypes[] = { 0x2E, 0x29, 0x2B };
  return indTypes;
}

