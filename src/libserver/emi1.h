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
 * @ingroup KNX_03_06_03_03
 * External Message Interface 1.x
 * @{
 */

#ifndef EIB_EMI1_H
#define EIB_EMI1_H

#include <chrono>

#include "emi_common.h"

/** EMI1 backend */
class EMI1Driver:public EMI_Common
{
public:
  EMI1Driver (LowLevelIface* c, IniSectionPtr& s, LowLevelDriver *i = nullptr);
  virtual ~EMI1Driver () = default;
  bool setup();
  void stop(bool err);
  void stopped(bool err);
  void recv_Data(CArray& c);

private:
  virtual void cmdEnterMonitor() override;
  virtual void cmdLeaveMonitor() override;
  virtual void cmdOpen() override;
  virtual void cmdClose() override;
  virtual const uint8_t * getIndTypes() const override;
  virtual EMIVer getVersion() const override
  {
    return vEMI1;
  }
  void sendLocal_done_cb(bool success);
  enum
  {
    N_bad,
    N_up,
    N_want_open, // open again when the current send_Local is done
    N_want_close, // close when the current send_Local is done
    N_down,
    N_table, // address table cleared, read it back or set the mode next
    N_mode, // mode set, read it back next
    N_read, // sending a read request
    N_read_wait, // read request sent, waiting for the reply
    N_pause, // waiting for the next attempt
  } sendLocal_done_next = N_bad;
  void do_send_Next();

  /** if a send_Local is in progress, remember what to do when it is done */
  bool defer(bool open);

  /** Open the interface step by step: read the address table's length, clear
   * it if necessary, set the mode, read the mode. Repeat if that fails.
   */
  bool verify_open;
  bool opening = false;
  std::chrono::steady_clock::time_point open_until; // no new attempt after this
  uint16_t read_addr; // memory address that is being read
  int read_value; // the reply, or -1
  int mode; // system status, when it was last read, or -1
  bool mode_readable = false; // the interface has told us its status, at least once
  bool table_ok; // the address table is clear
  bool table_cleared; // ... or should be, in the current attempt
  int table_writes; // how often we tried to clear it
  ev::timer open_timer;
  void open_timer_cb(ev::timer &w, int revents);
  bool time_left() const;
  void try_open();
  void retry_open(double delay);
  void clear_table();
  void set_mode();
  void send_read(uint16_t addr);
  void table_done();
  void mode_done();
  void opened();
  void read_done();
};

#endif

/** @} */
