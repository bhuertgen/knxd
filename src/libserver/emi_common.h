/*
    EIBD eib bus access and management daemon
    Copyright (C) 2005-2011 Martin Koegler <mkoegler@auto.tuwien.ac.at>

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

/**
 * @file
 * @ingroup KNX_03_06_03
 * External Message Interface
 * @{
 */

#ifndef EIB_EMI_COMMON_H
#define EIB_EMI_COMMON_H

#include <ev++.h>

#include "emi.h"
#include "link.h"
#include "lowlevel.h"
#include "router.h"

enum indTypes
{
  I_CONFIRM = 0,
  I_DATA = 1,
  I_BUSMON = 2,
};

enum EMIVer
{
  vERROR,
  vEMI1 = 1,
  vEMI2 = 2,
  vCEMI = 3,
  vRaw,
  vUnknown,
  vDiscovery,
  vTIMEOUT
};

enum E_state
{
  E_idle,
  E_timed_out, // but still waiting for sendNext
  E_pending, // a telegram must wait until the interface is open
  E_resend, // the same, but it has been sent already; the confirmation may still arrive
  // states after this mean that the timer is running
  E_wait, // waiting for sendNext and confirm
  E_wait_confirm, // sendNext did arrive but not the HL confirmation
};

EMIVer cfgEMIVersion(IniSectionPtr& s);

/** EMI common backend code */
class EMI_Common:public LowLevelFilter
{
public:
  EMI_Common (LowLevelIface* c, IniSectionPtr& s, LowLevelDriver *i = nullptr);
  virtual ~EMI_Common () = default;
  bool setup();
  void start();
  void started();
  void stop(bool err);
  void stopped(bool err);

  void send_L_Data (LDataPtr l);
  void do_send_Next();

  virtual CArray lData2EMI (uint8_t code, const LDataPtr &p) const
  {
    return L_Data_ToEMI(code, p);
  }

  virtual LDataPtr EMI2lData (const CArray & data) const
  {
    return EMI_to_L_Data(data, t);
  }

  virtual unsigned int maxPacketLen() const
  {
    return 0x10;
  }

  void recv_Data(CArray& c);
  void send_Data(CArray& c);

protected:
  /** driver to send/receive */
  float send_timeout; // max wait for confirmation
  int max_retries;

  virtual void cmdEnterMonitor() = 0;
  virtual void cmdLeaveMonitor() = 0;
  virtual void cmdOpen() = 0;
  virtual void cmdClose() = 0;
  virtual const uint8_t * getIndTypes() const = 0;
  virtual EMIVer getVersion() const = 0;

  /** Call this before opening the interface. It may already be open: USB
   * interfaces also call started() when they have been connected to the bus.
   * Telegrams wait until open_done(). The current one, if any, is repeated then.
   * Returns false if that one is still being sent; started() is called again
   * when that is done.
   */
  bool prepare_open();
  /** The interface is open */
  void open_done();

private:
  E_state state = E_idle;
  bool wait_confirm = false; // waiting for high-level cinfirm
  bool monitor = false;
  bool ready = false; // the interface is open
  bool reported = false; // ... and the upper layers know that
  // what to do when the current telegram has been sent
  enum { S_nothing, S_open, S_close } after_send = S_nothing;

  ev::timer timeout;
  void timeout_cb(ev::timer &w, int revents);
  CArray out; // caches the packet to send
  int retries;

  void read_cb(CArray *p);
};

using EMIptr = std::shared_ptr<EMI_Common>;

#endif

/** @} */
