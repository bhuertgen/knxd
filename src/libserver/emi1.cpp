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

#include "emi1.h"

#include "emi.h"

/** BCU memory: length of the address table. Zero: accept all group addresses */
#define BCU_ADDRTAB_LEN 0x0116
/** BCU memory: system status, i.e. which layers are active */
#define BCU_SYSTEM_STATUS 0x0060
#define BCU_STATUS_LINKLAYER 0x12
/** The bits for the link, transport and application layer. The others may differ */
#define BCU_STATUS_LAYERS 0x0E

/** The interface may lose messages for some seconds after it has been opened or
 * closed, so keep trying. Opening may take four seconds longer than OPEN_TIME;
 * the total must stay below the default of the "retry" filter's start-timeout.
 */
#define OPEN_TIME 5 // seconds
/** Some interfaces need 1.2 seconds for their first reply */
#define READ_TIMEOUT 1.5
#define RETRY_PAUSE 0.2
/** The address table is in the EEPROM, so don't write to it too often */
#define TABLE_WRITES 3
#define TABLE_PAUSE 1.0

EMI1Driver::EMI1Driver (LowLevelIface* c, IniSectionPtr& s, LowLevelDriver *i) : EMI_Common(c,s,i)
{
  t->setAuxName("EMI1");
  sendLocal_done.set<EMI1Driver,&EMI1Driver::sendLocal_done_cb>(this);
  open_timer.set<EMI1Driver,&EMI1Driver::open_timer_cb>(this);
}

bool
EMI1Driver::setup()
{
  if (!EMI_Common::setup())
    return false;
  verify_open = cfg->value("verify-open",true);
  return true;
}

void
EMI1Driver::stop(bool err)
{
  opening = false;
  open_timer.stop();
  EMI_Common::stop(err);
}

void
EMI1Driver::stopped(bool err)
{
  opening = false;
  open_timer.stop();
  cancel_Local();
  // We wanted to close the interface, so it doesn't matter if that went wrong.
  // The link would otherwise wait for being stopped again.
  if (sendLocal_done_next == N_down || sendLocal_done_next == N_want_close)
    err = false;
  sendLocal_done_next = N_bad;
  EMI_Common::stopped(err);
}

bool
EMI1Driver::defer(bool open)
{
  if (!is_local)
    return false;
  // once we're closing, that's final
  if (sendLocal_done_next != N_want_close && sendLocal_done_next != N_down)
    sendLocal_done_next = open ? N_want_open : N_want_close;
  return true;
}

void
EMI1Driver::cmdEnterMonitor()
{
  if (defer (true))
    return;
  sendLocal_done_next = N_up;
  const uint8_t t[] = { 0x46, 0x01, 0x00, 0x60, 0x90 };
  // pth_usleep (1000000);
  send_Local (CArray (t, sizeof (t)), 1);
}

void
EMI1Driver::sendLocal_done_cb(bool success)
{
  if (!success || sendLocal_done_next == N_bad)
    stop(true);
  else if (sendLocal_done_next == N_down)
    LowLevelFilter::stop(false);
  else if (sendLocal_done_next == N_up)
    opened();
  else if (sendLocal_done_next == N_want_open)
    started();
  else if (sendLocal_done_next == N_want_close)
    stop(false);
  else if (sendLocal_done_next == N_table)
    {
      if (verify_open && time_left())
        send_read (BCU_ADDRTAB_LEN);
      else
        set_mode();
    }
  else if (sendLocal_done_next == N_mode)
    send_read (BCU_SYSTEM_STATUS);
  else if (sendLocal_done_next == N_read)
    {
      sendLocal_done_next = N_read_wait;
      if (read_value >= 0) // it was faster
        read_done();
      else
        open_timer.start (READ_TIMEOUT,0);
    }
}

bool
EMI1Driver::time_left() const
{
  return std::chrono::steady_clock::now() < open_until;
}

void
EMI1Driver::try_open()
{
  table_cleared = false;
  // The reply also tells us that the BCU is listening. If we'd send several
  // messages at once while it isn't, all of them could get lost.
  if (verify_open && time_left())
    send_read (BCU_ADDRTAB_LEN);
  else if (!table_ok && table_writes < TABLE_WRITES)
    clear_table();
  else
    set_mode();
}

void
EMI1Driver::retry_open(double delay)
{
  sendLocal_done_next = N_pause;
  open_timer.start (delay,0);
}

void
EMI1Driver::clear_table()
{
  table_cleared = true;
  table_writes++;
  sendLocal_done_next = N_table;
  const uint8_t ta[] = { 0x46, 0x01, 0x01, 0x16, 0x00 }; // clear addr tab
  send_Local (CArray (ta, sizeof (ta)),1);
}

void
EMI1Driver::set_mode()
{
  sendLocal_done_next = verify_open ? N_mode : N_up;
  const uint8_t t[] = { 0x46, 0x01, 0x00, 0x60, BCU_STATUS_LINKLAYER };
  send_Local (CArray (t, sizeof (t)),1);
}

void
EMI1Driver::send_read(uint16_t addr)
{
  sendLocal_done_next = N_read;
  read_addr = addr;
  read_value = -1;
  const uint8_t t[] = { 0x4C, 0x01, (uint8_t)(addr >> 8), (uint8_t)(addr & 0xFF) };
  send_Local (CArray (t, sizeof (t)),1);
}

/** The value at read_addr has been read, or there was no reply */
void
EMI1Driver::read_done()
{
  open_timer.stop();
  if (read_addr == BCU_ADDRTAB_LEN)
    table_done();
  else
    mode_done();
}

void
EMI1Driver::table_done()
{
  table_ok = read_value == 0;
  if (table_ok)
    set_mode();
  else if (read_value < 0)
    {
      if (time_left())
        send_read (BCU_ADDRTAB_LEN);
      else if (table_writes < TABLE_WRITES)
        clear_table(); // it may work even though we can't read it
      else
        set_mode();
    }
  else if (table_writes >= TABLE_WRITES)
    set_mode();
  else if (!table_cleared)
    clear_table();
  else
    retry_open (TABLE_PAUSE);
}

void
EMI1Driver::mode_done()
{
  if (read_value >= 0)
    {
      mode = read_value;
      mode_readable = true;
    }
  bool mode_ok = read_value >= 0 && (mode & BCU_STATUS_LAYERS) == (BCU_STATUS_LINKLAYER & BCU_STATUS_LAYERS);

  if (mode_ok)
    {
      if (!table_ok)
        ERRORPRINTF (t, E_WARNING | 163, "EMI1: cannot verify that the interface's address table is clear, telegrams may be missing");
      opened();
    }
  else if (time_left())
    retry_open (RETRY_PAUSE);
  else if (mode >= 0)
    {
      ERRORPRINTF (t, E_ERROR | 162, "EMI1: the interface does not enter link layer mode: status %02x instead of %02x. If it works anyway, set verify-open=false", mode, BCU_STATUS_LINKLAYER);
      stop(true);
    }
  else if (mode_readable)
    {
      ERRORPRINTF (t, E_ERROR | 165, "EMI1: the interface does not reply any more");
      stop(true);
    }
  else
    {
      ERRORPRINTF (t, E_WARNING | 164, "EMI1: the interface does not reply, cannot verify its mode");
      opened();
    }
}

void
EMI1Driver::opened()
{
  opening = false;
  sendLocal_done_next = N_up;
  LowLevelFilter::started();
}

void
EMI1Driver::open_timer_cb(ev::timer &, int)
{
  if (sendLocal_done_next == N_read_wait)
    read_done();
  else if (sendLocal_done_next == N_pause)
    {
      TRACEPRINTF (t, 2, "not ready, trying again");
      try_open();
    }
}

void
EMI1Driver::recv_Data(CArray& c)
{
  // reply to a read request: code, length, address, data
  if (c.size() >= 5 && c[0] == 0x4B && c[1] == 1 &&
      (sendLocal_done_next == N_read || sendLocal_done_next == N_read_wait) &&
      ((c[2] << 8) | c[3]) == read_addr)
    {
      TRACEPRINTF (t, 2, "Read %04x: %02x", read_addr, c[4]);
      read_value = c[4];
      if (sendLocal_done_next == N_read_wait)
        read_done();
      return;
    }
  EMI_Common::recv_Data(c);
}

void
EMI1Driver::cmdLeaveMonitor()
{
  if (defer (false))
    return;
  sendLocal_done_next = N_down;
  uint8_t t[] = { 0x46, 0x01, 0x00, 0x60, 0xc0 };
  send_Local (CArray (t, sizeof (t)),1);
  // pth_usleep (1000000);
}

void
EMI1Driver::cmdOpen ()
{
  if (defer (true))
    return;
  if (!opening) // otherwise the interface has been reset; don't start over forever
    {
      opening = true;
      open_until = std::chrono::steady_clock::now() + std::chrono::seconds (OPEN_TIME);
      table_writes = 0;
      table_ok = false;
    }
  mode = -1;
  open_timer.stop();
  try_open();
}

void
EMI1Driver::cmdClose ()
{
  if (defer (false))
    return;
  if (wait_confirm_low)
    {
      sendLocal_done_next = N_want_close;
      return;
    }
  sendLocal_done_next = N_down;
  uint8_t t[] = { 0x46, 0x01, 0x00, 0x60, 0xc0 };
  send_Local (CArray (t, sizeof (t)),1);
}

void
EMI1Driver::do_send_Next ()
{
  if (sendLocal_done_next == N_want_close)
    {
      wait_confirm_low = false;
      cmdClose();
      return;
    }
  EMI_Common::do_send_Next();
}

const uint8_t *
EMI1Driver::getIndTypes() const
{
  static const uint8_t indTypes[] = { 0x4E, 0x49, 0x49 };
  return indTypes;
}
